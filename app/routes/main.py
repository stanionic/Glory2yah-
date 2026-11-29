"""
Main Routes Blueprint
Homepage and core pages
"""
import os
import random
import re
from flask import Blueprint, render_template, request, jsonify, current_app, flash, redirect, url_for, make_response
from app.services.ad_service import AdService
from app.services.redis_service import RedisService
from app import redis_client, limiter
from flask_login import current_user, login_required
from app.models.admin_settings import AdminSettings
from app.services.gkach_service import GkachService
from datetime import datetime
from flask import request as flask_req

main_bp = Blueprint('main', __name__)


# #region debug-point H:main-index-entry (H1 H2 H3)
import json as _dbg_json, os as _dbg_os, threading as _dbg_thr, time as _dbg_time
_DBG_P = '.dbg/marketplace-approved-ads-empty-state.env'
_DBG_U, _DBG_S = 'http://127.0.0.1:7777/event', 'marketplace-approved-ads-empty-state'
try:
    with open(_DBG_P) as _dbg_f:
        _dbg_c = _dbg_f.read()
        for _dbg_l in _dbg_c.split('\n'):
            if _dbg_l.startswith('DEBUG_SERVER_URL='): _DBG_U = _dbg_l.split('=',1)[1].strip()
            elif _dbg_l.startswith('DEBUG_SESSION_ID='): _DBG_S = _dbg_l.split('=',1)[1].strip()
except Exception:
    pass
_DBG_LOCK = _dbg_thr.Lock()
_DBG_NDJSON = '.dbg/trae-debug-log-marketplace-approved-ads-empty-state.ndjson'
def _dbg_log(hypothesisId, msg, data=None, runId='post', location='main.py'):
    try:
        import urllib.request as _ur
        payload = {'sessionId': _DBG_S, 'runId': runId, 'hypothesisId': hypothesisId,
                   'location': location, 'msg': '[DEBUG] '+msg,
                   'data': data or {}, 'ts': int(_dbg_time.time()*1000)}
        body = _dbg_json.dumps(payload).encode()
        try:
            _ur.urlopen(_ur.Request(_DBG_U, data=body, headers={'Content-Type':'application/json'}), timeout=1).read()
            return
        except Exception:
            pass
        with _DBG_LOCK:
            _dbg_os.makedirs('.dbg', exist_ok=True)
            with open(_DBG_NDJSON, 'a', encoding='utf-8') as f:
                f.write(_dbg_json.dumps(payload)+'\n')
    except Exception:
        pass
# #endregion

# #region debug-point V:publish-video-not-loading (H1..H5)
_DBG_P_V = '.dbg/publish-video-not-loading.env'
_DBG_U_V, _DBG_S_V = 'http://127.0.0.1:7777/event', 'publish-video-not-loading'
try:
    with open(_DBG_P_V) as _dbg_fv:
        _dbg_cv = _dbg_fv.read()
        for _dbg_lv in _dbg_cv.split('\n'):
            if _dbg_lv.startswith('DEBUG_SERVER_URL='): _DBG_U_V = _dbg_lv.split('=',1)[1].strip()
            elif _dbg_lv.startswith('DEBUG_SESSION_ID='): _DBG_S_V = _dbg_lv.split('=',1)[1].strip()
except Exception:
    pass
_DBG_LOCK_V = _dbg_thr.Lock()
_DBG_NDJSON_V = '.dbg/trae-debug-log-publish-video-not-loading.ndjson'
def _dbg_vlog(hypothesisId, msg, data=None, runId='pre', location='main.py'):
    try:
        import urllib.request as _urv
        payload = {'sessionId': _DBG_S_V, 'runId': runId, 'hypothesisId': hypothesisId,
                   'location': location, 'msg': '[DEBUG] '+msg,
                   'data': data or {}, 'ts': int(_dbg_time.time()*1000)}
        body_v = _dbg_json.dumps(payload).encode()
        try:
            _urv.urlopen(_urv.Request(_DBG_U_V, data=body_v, headers={'Content-Type':'application/json'}), timeout=1).read()
            return
        except Exception:
            pass
        with _DBG_LOCK_V:
            _dbg_os.makedirs('.dbg', exist_ok=True)
            with open(_DBG_NDJSON_V, 'a', encoding='utf-8') as fv:
                fv.write(_dbg_json.dumps(payload)+'\n')
    except Exception:
        pass
# #endregion


@main_bp.route('/search', methods=['GET'])
def search():
    """P1 FIX B02 — dispatcher for base.html <form action="/search"> (404 before)"""
    try:
        q = (request.args.get('q') or '').strip()
        category = (request.args.get('category') or '').strip()
        location = (request.args.get('location') or '').strip()
        try:
            return redirect(url_for('marketplace.index', q=q, category=category, location=location))
        except Exception:
            posts = []
            if q:
                from app.models.ad import Ad
                like = f"%{q}%"
                posts = Ad.query.filter(
                    Ad.admin_status == 'approved',
                    db.or_(Ad.title.ilike(like), Ad.description.ilike(like))
                ).order_by(Ad.created_at.desc()).limit(50).all()
            return render_template('index.html', posts=posts or [], marketplace_ads=[], current_user=current_user)
    except Exception as e:
        current_app.logger.error(f"Search error: {e}")
        return redirect(url_for('main.index'))


@main_bp.route('/')
def index():
    """Homepage with Facebook-style feed and stories - Split layout with posts and ads carousel"""
    # Flush Redis approved-ads cache (prevents stale 'sell-only' cached rows from
    # pre-200eaea builds hiding all approved 'publish' type ads from carousels/feeds)
    try:
        from app.services.redis_service import RedisService
        from app import redis_client as _rc
        _rs = RedisService(_rc)
        _rs.invalidate_approved_ads()
    except Exception:
        pass
    # #region debug-point C:main-cache-flushed (H3)
    _dbg_log('C', 'main.index() cache flushed; starting DB query for ALL approved ads (sell+publish)',
             {'route': '/'}, location='main.py:index:entry')
    # #endregion

    # Robust ad-to-dict helper: NEVER raise on missing columns (legacy SQLite DBs on
    # Render may skip ALTER TABLE migrations for quantity/publish_fee_gkach causing
    # AttributeError → empty feed silently)
    def _safe_ad_to_dict(ad):
        try:
            return ad.to_dict()
        except Exception:
            import re as _re
            def _g(attr, default=None):
                try:
                    v = getattr(ad, attr, default)
                    return default if v is None else v
                except Exception:
                    return default
            url = (_g('description', '') or '').strip() if _g('media_type') == 'url' else None
            video_id = None
            embed_url = None
            if url:
                yt = _re.search(r'(?:youtube\.com\/(?:watch\?v=|shorts\/|embed\/)|youtu\.be\/)([a-zA-Z0-9_-]{11})', url)
                if yt:
                    video_id = yt.group(1)
                    embed_url = f'https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1&playsinline=1&rel=0&enablejsapi=1'
                else:
                    vm = _re.search(r'(?:vimeo\.com\/)([0-9]+)', url)
                    if vm:
                        video_id = vm.group(1)
                        embed_url = f'https://player.vimeo.com/video/{video_id}?autoplay=1&muted=1&playsinline=1'
            images_list = []
            try:
                imgs = _g('images', '') or ''
                if imgs:
                    images_list = [i.strip() for i in str(imgs).split(',') if i and i.strip()]
            except Exception:
                pass
            video_name = _g('video')
            if video_name:
                try:
                    from flask import url_for as _uf
                    video_url = _uf('static', filename='uploads/' + str(video_name))
                except Exception:
                    video_url = '/static/uploads/' + str(video_name)
            else:
                video_url = None
            qty = _g('quantity', None)
            if qty is None:
                qty = 1 if _g('ad_type', 'sell') == 'sell' else 0
            created = None
            try:
                if ad.created_at is not None:
                    created = ad.created_at.isoformat()
            except Exception:
                pass
            return {
                'id': _g('id'),
                'ad_id': _g('ad_id', ''),
                'user_whatsapp': _g('user_whatsapp', ''),
                'title': _g('title', ''),
                'description': _g('description', ''),
                'media_type': _g('media_type', 'images'),
                'images': images_list,
                'video': video_name,
                'video_url': video_url,
                'video_id': video_id,
                'embed_url': embed_url,
                'ad_type': _g('ad_type', 'sell'),
                'price_gkach': _g('price_gkach', 0) or 0,
                'quantity': qty,
                'publish_fee_gkach': _g('publish_fee_gkach', 1000) or 1000,
                'category': _g('category') or 'other',
                'admin_status': _g('admin_status', 'under_review'),
                'payment_status': _g('payment_status', 'pending'),
                'like_count': _g('like_count', 0) or 0,
                'star_count': _g('star_count', 0) or 0,
                'view_count': _g('view_count', 0) or 0,
                'share_count': _g('share_count', 0) or 0,
                'created_at': created,
            }

    try:
        # Get posts for left side (social feed) - wrap safely
        try:
            posts = AdService.get_approved_ads(page=1, per_page=10)
        except Exception as posts_err:
            current_app.logger.warning(f"main.index AdService.get_approved_ads failed fallback DB query: {posts_err}")
            from app.models.ad import Ad as _Ad
            posts_db = _Ad.query.filter_by(admin_status='approved').order_by(_Ad.created_at.desc()).limit(10).all()
            posts = [_safe_ad_to_dict(a) for a in posts_db]

        # Get ALL approved marketplace ads for carousel - ALL approved types (sell + publish)
        # show up in Mache. Approved announcements / services / jobs etc. must be visible.
        from app.models.ad import Ad
        marketplace_ads = Ad.query.filter_by(admin_status='approved').order_by(Ad.created_at.desc()).all()
        marketplace_ads_dict = [_safe_ad_to_dict(ad) for ad in marketplace_ads]

        # #region debug-point V:main-index-video-breakdown (H2 H5)
        try:
            post_video_cnt = sum(1 for p in (posts or []) if (p.get('media_type')=='video' and (p.get('video') or p.get('video_url'))))
            mp_video_cnt = sum(1 for p in (marketplace_ads_dict or []) if (p.get('media_type')=='video' and (p.get('video') or p.get('video_url'))))
            post_missing_video_url = sum(1 for p in (posts or []) if p.get('media_type')=='video' and not p.get('video_url'))
            _dbg_vlog('H2', f'main.index() video ads breakdown: posts video_count={post_video_cnt}; carousel video_count={mp_video_cnt}; posts(mt=video & no video_url)={post_missing_video_url}',
                     {'posts_video_count': post_video_cnt, 'carousel_video_count': mp_video_cnt, 'posts_with_video_missing_url': post_missing_video_url},
                     location='main.py:index:video-breakdown')
        except Exception:
            pass
        # #endregion

        # #region debug-point C:main-index-success-exit (H1 H2 H3)
        from collections import Counter as _Cnt
        posts_types = dict(_Cnt(p.get('ad_type','?') for p in (posts or [])))
        mp_types = dict(_Cnt(p.get('ad_type','?') for p in (marketplace_ads_dict or [])))
        _dbg_log('C', f'main.index() exit success posts.len={len(posts or [])} types={posts_types}; carousel ads.len={len(marketplace_ads_dict)} types={mp_types}',
                 {'posts_len': len(posts or []), 'posts_types': posts_types,
                  'marketplace_ads_len': len(marketplace_ads_dict), 'marketplace_types': mp_types},
                 location='main.py:index:exit-ok')
        # #endregion
        return render_template(
            'index.html',
            posts=posts,
            marketplace_ads=marketplace_ads_dict,
            current_user=current_user
        )
    except Exception as e:
        import traceback as _tb
        current_app.logger.error(f"FATAL main.index exception: {e}\n{_tb.format_exc()}")
        # #region debug-point C:main-index-fatal (H4)
        _dbg_log('C', f'main.index() FATAL exception swallowed',
                 {'exception': str(e), 'stack': _tb.format_exc()[:800]},
                 location='main.py:index:exit-fatal')
        # #endregion
        return render_template(
            'index.html',
            posts=[],
            marketplace_ads=[],
            current_user=current_user
        )


@main_bp.route('/tv')
def tv():
    # Check if user has a session start time
    from flask import session
    if 'gadematch_start' not in session:
        session['gadematch_start'] = datetime.now().isoformat()
    
    # Calculate time elapsed
    start_time = datetime.fromisoformat(session['gadematch_start'])
    elapsed = (datetime.now() - start_time).total_seconds() / 60  # in minutes
    
    # Fetch admin settings for popup configuration
    admin_settings = AdminSettings.get_all_settings()
    enable_gkach_notice = admin_settings.get('enable_gkach_notice') == 'True'
    gkach_required_amount = int(admin_settings.get('gkach_required_amount', 1000))
    gkach_target_date_str = admin_settings.get('gkach_target_date', '2026-06-20')
    gkach_target_date = datetime.strptime(gkach_target_date_str, '%Y-%m-%d') if gkach_target_date_str else datetime(2026, 6, 20)

    current_time = datetime.now()

    # Check if user is logged in
    if not current_user.is_authenticated:
        # If not logged in and time is up (over 45 minutes)
        if elapsed > 45:
            flash('Ou dwe konekte pou kontinye gade GADE MATCH!', 'error')
            return redirect(url_for('auth.login'))
    
    # If Gkach notice is enabled and conditions are met
    if current_user.is_authenticated and enable_gkach_notice and current_time < gkach_target_date and current_user.get_gkach_balance() < gkach_required_amount:
        flash(f'Aksè a GADE MATCH mande {gkach_required_amount} GKACH anvan {gkach_target_date.strftime("%d %b %Y")}. Tanpri achte GKACH.', 'error')
        return redirect(url_for('main.index'))  # Redirect to index to show GKACH popup

    return render_template('tv.html', 
                           is_logged_in=current_user.is_authenticated,
                           gkach_balance=current_user.get_gkach_balance() if current_user.is_authenticated else 0,
                           admin_settings=admin_settings)


@main_bp.route('/gadematch')
def gadematch():
    # Check if user has a session start time
    from flask import session
    if 'gadematch_start' not in session:
        session['gadematch_start'] = datetime.now().isoformat()
    
    # Calculate time elapsed
    start_time = datetime.fromisoformat(session['gadematch_start'])
    elapsed = (datetime.now() - start_time).total_seconds() / 60  # in minutes
    
    # Fetch admin settings for popup configuration
    admin_settings = AdminSettings.get_all_settings()
    enable_gkach_notice = admin_settings.get('enable_gkach_notice') == 'True'
    gkach_required_amount = int(admin_settings.get('gkach_required_amount', 1000))
    gkach_target_date_str = admin_settings.get('gkach_target_date', '2026-06-20')
    gkach_target_date = datetime.strptime(gkach_target_date_str, '%Y-%m-%d') if gkach_target_date_str else datetime(2026, 6, 20)

    current_time = datetime.now()

    # Check if user is logged in
    if not current_user.is_authenticated:
        # If not logged in and time is up (over 45 minutes)
        if elapsed > 45:
            flash('Ou dwe konekte pou kontinye gade GADE MATCH!', 'error')
            return redirect(url_for('auth.login'))
    
    # If Gkach notice is enabled and conditions are met
    if current_user.is_authenticated and enable_gkach_notice and current_time < gkach_target_date and current_user.get_gkach_balance() < gkach_required_amount:
        flash(f'Aksè a GADE MATCH mande {gkach_required_amount} GKACH anvan {gkach_target_date.strftime("%d %b %Y")}. Tanpri achte GKACH.', 'error')
        return redirect(url_for('main.index'))  # Redirect to index to show GKACH popup

    return render_template('tv.html', 
                           is_logged_in=current_user.is_authenticated,
                           gkach_balance=current_user.get_gkach_balance() if current_user.is_authenticated else 0,
                           admin_settings=admin_settings)


# =============================================================================
# PWA — root-scoped service worker + manifest
#
# A service worker can only control the folder it is served from (and deeper).
# static/sw.js is therefore served at `/sw.js` so its scope is '/' and it can
# wrap the whole site. Without a registered SW Chrome never fires
# `beforeinstallprompt`, so the install popup did nothing at all and there was
# no offline mode — i.e. the PWA was effectively dead. `install.js` registers
# this URL.
# =============================================================================
@main_bp.route('/sw.js')
def serve_service_worker():
    from flask import send_from_directory
    resp = make_response(send_from_directory(current_app.static_folder, 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript; charset=utf-8'
    # Must revalidate on every load, otherwise a stale worker keeps controlling
    # clients for up to 24h and a fix never reaches the users.
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    resp.headers['Service-Worker-Allowed'] = '/'
    return resp


@main_bp.route('/manifest.json')
def serve_pwa_manifest():
    from flask import send_from_directory
    resp = make_response(send_from_directory(current_app.static_folder, 'manifest.json'))
    resp.headers['Content-Type'] = 'application/manifest+json; charset=utf-8'
    resp.headers['Cache-Control'] = 'public, max-age=3600'
    return resp


@main_bp.route('/health')
def health_check():
    """Health check endpoint"""
    redis_service = RedisService(redis_client)

    health = {
        'status': 'healthy',
        'redis': redis_service.ping(),
        'database': True  # Will check DB connection
    }

    # DIAGNOSTIC: tell apart "REDIS_URL not injected" from "Redis unreachable".
    # Only the host is reported, and credentials are always stripped.
    try:
        from flask import current_app
        raw_url = current_app.config.get('REDIS_URL') or ''
        safe_url = raw_url
        if '@' in safe_url:
            scheme, rest = safe_url.split('://', 1) if '://' in safe_url else ('', safe_url)
            safe_url = f'{scheme}://***@{rest.split("@", 1)[1]}' if scheme else '***@' + rest.split('@', 1)[1]
        health['redis_detail'] = {
            'url_configured': bool(current_app.config.get('REDIS_URL_CONFIGURED')),
            'host': safe_url,
            'init_error': current_app.config.get('REDIS_INIT_ERROR'),
        }
    except Exception:
        pass

    try:
        # FIX: SQLAlchemy 2.x rejects raw string SQL — must wrap in text().
        # Before, db.session.execute('SELECT 1') ALWAYS raised ArgumentError, so
        # /health returned 503 "database=False" even when the DB was reachable,
        # making Render's healthCheckPath (/health) permanently "unhealthy".
        from sqlalchemy import text
        from app import db
        db.session.execute(text('SELECT 1'))
        health['database'] = True
    except Exception:
        health['database'] = False
        health['status'] = 'unhealthy'

    # DIAGNOSTIC (additive, non-destructive): reveal the ACTUAL DB backend and
    # whether the Render persistent disk is attached. 'database:true' above only
    # proves SELECT 1 worked on WHICHEVER DB is connected (Postgres OR the silent
    # SQLite fallback) — it can NOT distinguish a durable backend from an
    # EPHEMERAL SQLite file that is wiped on every cold-start/restart. When that
    # happens users lose their accounts and have to re-register (the reported
    # "sessions not saved / recreate accounts" bug), so we surface the truth.
    # Only safe, non-secret booleans/scheme are reported — never the DSN.
    try:
        import os as _os
        from flask import current_app
        dsn = str(current_app.config.get('SQLALCHEMY_DATABASE_URI') or '')
        low = dsn.lower()
        is_pg = low.startswith(('postgresql://', 'postgres://'))
        is_sqlite = low.startswith('sqlite')
        inst = str(current_app.config.get('INSTANCE_DIR') or '')
        on_render = bool(_os.environ.get('RENDER') or current_app.config.get('ON_RENDER'))
        _RENDER_DISK = '/opt/render/project/src/instance'
        inst_abs = _os.path.abspath(inst) if inst else ''
        on_persist = (_RENDER_DISK in inst_abs) if (on_render and inst_abs) else None
        health['database_detail'] = {
            'scheme': 'postgresql' if is_pg else ('sqlite' if is_sqlite else 'other'),
            'is_postgres': is_pg,
            'sqlite_fallback_active': bool(current_app.config.get('PRODUCTION_SQLITE_FALLBACK')) or _os.environ.get('G2Y_PG_FALLBACK_ACTIVE') == '1',
            'fallback_file': current_app.config.get('PRODUCTION_SQLITE_FALLBACK_FILE'),
            'on_render': on_render,
            'instance_on_persistent_disk': on_persist,
        }
    except Exception:
        pass

    # DIAGNOSTIC: the boot-to-boot durability canary. 'instance_on_persistent_disk'
    # above is only a PATH STRING comparison, so it happily says "true" on an
    # ephemeral folder. storage_persisted is measured instead: it compares the
    # journal kept inside instance/ with a pointer kept outside it, across real
    # restarts, and it is the field that proves whether accounts survive.
    try:
        from app.utils.persistence import health_summary as _persist_summary
        state = current_app.config.get('PERSISTENCE_BOOT_STATE')
        summary = _persist_summary(state)
        if summary is not None:
            summary['sqlite_fallback_candidates'] = current_app.config.get(
                'SQLITE_FALLBACK_CANDIDATES')
        health['auth_persistence'] = summary
    except Exception:
        health['auth_persistence'] = None
    
    status_code = 200 if health['status'] == 'healthy' else 503
    return jsonify(health), status_code


@main_bp.route('/about')
def about():
    """About page"""
    return render_template('about.html')


@main_bp.route('/terms')
def terms():
    """Terms and conditions"""
    return render_template('terms.html')


@main_bp.route('/privacy')
def privacy():
    """Privacy policy"""
    return render_template('privacy.html')


@main_bp.route('/contact')
def contact():
    """Contact page"""
    return render_template('contact.html')


@main_bp.route('/api/stories')
def api_stories():
    """API endpoint for stories"""
    try:
        from app.models.story import Story
        stories = Story.query.filter_by(admin_status='approved').order_by(Story.created_at.desc()).all()
        stories_dict = [story.to_dict() for story in stories]
        
        return jsonify({
            'success': True,
            'stories': stories_dict
        })
    except Exception as e:
        current_app.logger.error(f"Error loading stories: {str(e)}")
        return jsonify({
            'success': False,
            'stories': []
        })


@main_bp.route('/api/feed')
def api_feed():
    """API endpoint for infinite scroll feed"""
    from app.utils.validators import validate_pagination, ValidationError
    try:
        page, per_page = validate_pagination(
            request.args.get('page'),
            request.args.get('per_page')
        )
    except ValidationError as e:
        current_app.logger.warning(f"Invalid pagination parameters: {e}")
        return jsonify({'success': False, 'message': str(e)}), 400
    
    try:
        ads = AdService.get_approved_ads(page=page, per_page=per_page)
        
        return jsonify({
            'success': True,
            'ads': ads,
            'page': page
        })
    except Exception as e:
        current_app.logger.error(f"Error in api_feed: {e}")
        return jsonify({'success': False, 'ads': []}), 500


@main_bp.route('/api/ads/<ad_id>/like', methods=['POST'])
def api_like_ad(ad_id):
    """API endpoint to like an ad"""
    try:
        AdService.increment_likes(ad_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False}), 500


@main_bp.route('/api/ads/<ad_id>/share', methods=['POST'])
def api_share_ad(ad_id):
    """API endpoint to track ad shares"""
    try:
        AdService.increment_shares(ad_id)
        return jsonify({'success': True})
    except Exception as e:
        return jsonify({'success': False}), 500


@main_bp.route('/api/ads/trending')
def api_ads_trending():
    """API endpoint for trending ads"""
    try:
        from app.models.ad import Ad
        trending = Ad.query.filter_by(admin_status='approved').order_by(Ad.view_count.desc()).limit(10).all()
        return jsonify({
            'success': True,
            'ads': [ad.to_dict() for ad in trending]
        })
    except Exception as e:
        current_app.logger.error(f"Error in api_ads_trending: {e}")
        return jsonify({'success': False, 'ads': []}), 500


@main_bp.route('/api/gkach/balance')
def api_gkach_balance():
    """API endpoint to get user's Gkach balance"""
    if not current_user.is_authenticated:
        return jsonify({'balance': 0})
    
    try:
        balance = current_user.get_gkach_balance()
        return jsonify({'balance': balance})
    except Exception as e:
        return jsonify({'balance': 0})


@main_bp.route('/api/posts/create', methods=['POST'])
def create_post():
    """Create a text, URL, or image post.

    - text/url : JSON body   -> {content: str, type: 'text'|'url'}
    - image    : multipart   -> form {content: caption (optional), type: 'image'}
                               + file field `image` (max 10 MB)
    ALL ads (sell OR publish) must be approved by an ADMIN before going online,
    so a new social post starts as 'under_review' (no Gkach payment required).
    """
    from app.models.ad import Ad
    from app import db
    import uuid
    import os
    from app.utils.validators import sanitize_text, validate_url, validate_file_upload, ValidationError
    
    if not current_user.is_authenticated:
        return jsonify({'success': False, 'message': 'Login required'}), 401
    
    try:
        # ── Payload detection: multipart (image upload) vs JSON (text/url) ──
        is_multipart = (request.mimetype == 'multipart/form-data') or bool(request.files)

        if is_multipart:
            post_type = (request.form.get('type') or 'image').lower()
            content = sanitize_text((request.form.get('content') or '').strip())

            if post_type != 'image':
                raise ValidationError('Tip post pa rekonèt')

            # Validate + persist the uploaded image
            image_file = request.files.get('image')
            if not image_file or not image_file.filename:
                raise ValidationError('Tanpri chwazi yon imaj')

            allowed = current_app.config.get(
                'ALLOWED_IMAGE_EXTENSIONS', {'png', 'jpg', 'jpeg', 'gif', 'webp'}
            )
            # Extension + size + magic-number (content) validation, and block
            # dangerous / double-extension filenames.
            validate_file_upload(image_file, allowed, max_size_mb=10)

            ext = image_file.filename.rsplit('.', 1)[1].lower()
            filename = f'{uuid.uuid4().hex}.{ext}'
            upload_folder = current_app.config.get('UPLOAD_FOLDER', os.path.join('static', 'uploads'))
            try:
                os.makedirs(upload_folder, exist_ok=True)
            except Exception:
                pass
            try:
                image_file.seek(0)
            except Exception:
                pass
            image_file.save(os.path.join(upload_folder, filename))
        else:
            data = request.get_json(silent=True) or {}
            content = sanitize_text((data.get('content') or '').strip())
            post_type = (data.get('type') or 'text').lower()

            if post_type not in ('text', 'url'):
                raise ValidationError('Tip post pa rekonèt')
            if not content:
                return jsonify({'success': False, 'message': 'Kontni obligatwa'}), 400

            # Validate content size (10MB max) for text
            if post_type == 'text':
                content_size = len(content.encode('utf-8'))
                max_size = 10 * 1024 * 1024
                if content_size > max_size:
                    raise ValidationError('Teks twò long (10MB max)')

            # Validate URL format for URL posts
            if post_type == 'url':
                content = validate_url(content)

        # ── Build post media fields ──
        if post_type == 'url':
            media_type = 'url'
            title = 'Post Lyen'
        elif post_type == 'image':
            media_type = 'images'
            title = 'Post Foto'
        else:
            media_type = 'text'
            title = 'Post Teks'

        # description is NOT NULL on the model, so default image captions
        # and require text/url to have content (already enforced above).
        description = content or ('Foto' if post_type == 'image' else '')

        # Create new post
        post_id = str(uuid.uuid4())
        
        new_post = Ad(
            ad_id=post_id,
            user_whatsapp=current_user.whatsapp,
            title=title,
            description=description,
            media_type=media_type,
            images=filename if post_type == 'image' else None,
            ad_type='publish',  # Social post, not for sale
            price_gkach=0,
            # ALL ads (sell OR publish) must be approved by an ADMIN before they
            # go online. A new social post therefore starts as 'under_review'
            # (NOT auto-approved) and only appears in the feed / carousel once an
            # admin approves it (admin_status -> 'approved').
            admin_status='under_review',
            payment_status='pending'
        )
        
        db.session.add(new_post)
        db.session.commit()

        # ── ADMIN APPROVAL TRAFFIC ───────────────────────────────────────────
        # A brand-new post lands in the admin approval queue. Alert the admin
        # (WhatsApp +50942882076 + in-app notification centre). Never raises.
        try:
            from app.services.admin_approval_alerts import alert_ad_awaiting_review
            alert_ad_awaiting_review(new_post)
        except Exception as _alert_err:
            current_app.logger.warning('admin approval alert failed for post %s: %s',
                                       post_id, _alert_err)
        
        return jsonify({
            'success': True,
            'message': 'Post ou an soumèt! L ap tann apwobasyon administratè anvan li parèt an liy.',
            'status': 'under_review',
            'post': new_post.to_dict()
        })
        
    except ValidationError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except Exception as e:
        db.session.rollback()
        current_app.logger.error(f"Error creating post: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan kreyasyon post'}), 500


@main_bp.route('/achte_gkach', methods=['GET', 'POST'])
@limiter.limit('5 per hour', methods=['POST'])
def achte_gkach():
    """Page to request Gkach purchase"""
    if request.method == 'POST':
        from app import db
        from app.models.user_gkach import UserGkach
        from flask_login import current_user
        import uuid
        from datetime import datetime
        import os
        from app.utils.validators import ValidationError
        from app.services.gkach_proof_service import save_gkach_proof
        
        try:
            whatsapp = request.form.get('whatsapp', current_user.whatsapp if current_user.is_authenticated else '')
            amount = request.form.get('amount', 0)
            amount = int(amount) if amount else 0
            
            if not whatsapp or amount <= 0:
                flash('Veuillez fournir un numéro WhatsApp et un montant valides', 'danger')
                return redirect(url_for('main.achte_gkach'))
            
            # Check for file upload
            if 'document' not in request.files:
                flash('Veuillez télécharger un document de preuve de paiement.', 'danger')
                return redirect(url_for('main.achte_gkach'))
            
            file = request.files['document']
            if file.filename == '':
                flash('Veuillez télécharger un document de preuve de paiement.', 'danger')
                return redirect(url_for('main.achte_gkach'))

            try:
                filename = save_gkach_proof(file, max_size_mb=10)
            except ValidationError as validation_error:
                flash(str(validation_error), 'danger')
                return redirect(url_for('main.achte_gkach'))
            
            # Get or create user gkach account
            account = UserGkach.query.filter_by(user_whatsapp=whatsapp).first()
            if not account:
                account = UserGkach(
                    user_whatsapp=whatsapp,
                    user_id=current_user.id if current_user.is_authenticated else None,
                    gkach_balance=0,
                    gkach_requests='[]'
                )
                db.session.add(account)
                db.session.commit()
            
            # Save request
            import json
            if not account.gkach_requests or account.gkach_requests == '[]':
                requests_list = []
            else:
                requests_list = json.loads(account.gkach_requests)
            
            new_request = {
                'request_id': str(uuid.uuid4()),
                'amount': amount,
                'status': 'pending',
                'document': filename,
                'requested_at': datetime.now().strftime('%d/%m/%Y %H:%M')
            }
            requests_list.append(new_request)
            
            account.gkach_requests = json.dumps(requests_list)
            db.session.commit()

            # This legacy form also creates a pending recharge approval.
            try:
                from app.services.admin_approval_alerts import alert_recharge_request
                alert_recharge_request(
                    whatsapp, amount,
                    request_id=new_request['request_id'],
                    currency='HTG', payment_method='payment proof',
                )
            except Exception as _alert_err:
                current_app.logger.warning('legacy GKach approval alert failed: %s',
                                           _alert_err)
            
            flash('Demann ou a voye avèk siksè ak dokiman prèv! Administratè a pral kontakte w sou WhatsApp.', 'success')
            
            # Redirect to home or success page
            return redirect(url_for('main.index'))
            
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error in achte_gkach: {e}")
            flash('Erè pandan soumisyon demann ou a.', 'danger')
    
    return render_template('achte_gkach.html')


# =========================================================================
# ADS PUBLISH PAYMENT FLOW
# =========================================================================
# Every published ad costs ADS_PUBLISH_FEE = 1000 Gkach.
#   - Flow: submit_ad() creates Ad (payment_status='pending')
#           -> redirects HERE so user uploads Moncash/Netcash proof
#           -> admin panel sets payment_status='verified'
#           -> THEN admin can set admin_status='approved'
#              (guarded in admin.py update_ad_status())
# =========================================================================
ADS_PUBLISH_FEE = 1000


@main_bp.route('/upload_payment/<ad_id>', methods=['GET', 'POST'])
@login_required
def upload_payment(ad_id):
    """Upload Moncash/Netcash screenshot proof to pay for an ad publication.

    * Always enforces ADS_PUBLISH_FEE (1000 Gkach) regardless of what the
      client sends.
    * Owner-only: redirects to my_ads if someone tries to upload proof for
      an ad that isn't theirs.
    * After upload: payment_status stays 'pending' (admin must manually
      mark 'verified' / 'rejected'). This prevents auto-approval scams.
    """
    from app import db
    from app.models.ad import Ad
    import uuid

    ad = Ad.query.filter_by(ad_id=ad_id).first()
    if not ad:
        flash('Piblisite sa a pa egziste.', 'error')
        return redirect(url_for('auth.my_ads'))

    if ad.user_whatsapp != current_user.whatsapp:
        flash('Ou pa gen dwa modifye piblisite lòt moun!', 'error')
        return redirect(url_for('auth.my_ads'))

    # Lock-in the publication fee (always 1000 Gkach) for backwards compat
    # with rows created before the column existed.
    if not ad.publish_fee_gkach or ad.publish_fee_gkach <= 0:
        ad.publish_fee_gkach = ADS_PUBLISH_FEE
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

    fee = int(ad.publish_fee_gkach or ADS_PUBLISH_FEE)
    rate = float(current_app.config.get('GKACH_TO_HTG_RATE', 1.2) or 1.2)
    fee_htg = round(float(fee) * rate, 2)

    if request.method == 'POST':
        try:
            accept_terms = request.form.get('accept_terms', '')
            if str(accept_terms).lower() not in ('on', 'true', '1', 'yes', 'oui'):
                raise ValueError(
                    "Ou dwe li epi aksepte Kondisyon ak Règleman anvan ou voye prèv la."
                )

            if 'payment_proof' not in request.files:
                raise ValueError('Tanpri chwazi yon fichye prèv pèman (screenshot).')

            file = request.files['payment_proof']
            if not file or not file.filename:
                raise ValueError('Tanpri chwazi yon fichye prèv pèman.')

            ext = (
                file.filename.rsplit('.', 1)[-1].lower()
                if '.' in file.filename else 'jpg'
            )
            allowed_proof_exts = {'jpg', 'jpeg', 'png', 'gif', 'webp', 'pdf'}
            if ext not in allowed_proof_exts:
                raise ValueError('Fòma fichye pa aksepte. Itilize JPG, PNG, GIF, PDF oswa WEBP.')

            # ============ ROBUST 3-LAYER PERSISTENCE ============
            # Belt + suspenders + harness: identical staging/fallback pattern
            # used by submit_ad so Render disk I/O failures, permission errors,
            # and cross-filesystem move exceptions never crash a payment-proof
            # upload (missing payment proof = admin can't verify = ad stuck in
            # pending forever — the #1 "my ad never posted" cause on live).
            def _res_up_dir(key_env, fallback_rel):
                raw_dir = current_app.config.get(key_env)
                if raw_dir and os.path.isabs(raw_dir):
                    return os.path.abspath(raw_dir)
                cand = raw_dir or fallback_rel
                if os.path.isabs(cand):
                    return os.path.abspath(cand)
                return os.path.abspath(os.path.join(current_app.root_path, '..', cand))

            up_final = _res_up_dir('UPLOAD_FOLDER', os.path.join('static', 'uploads'))
            up_stage = _res_up_dir('STAGING_UPLOAD_FOLDER', os.path.join('instance', 'uploads_staging'))
            up_backup = _res_up_dir('BACKUP_UPLOAD_FOLDER', os.path.join('instance', 'uploads_backup'))
            try: os.makedirs(up_final, exist_ok=True)
            except Exception: pass
            try: os.makedirs(up_stage, exist_ok=True)
            except Exception: up_stage = up_final
            try: os.makedirs(up_backup, exist_ok=True)
            except Exception: up_backup = None

            import threading as _thr
            import shutil as _shutil_proof
            import hashlib as _hashlib_proof
            from app.utils.validators import validate_file_upload as _vfu_proof
            from app.utils.validators import ValidationError as _VE

            def _bg_backup_proof(src_p, dst_p):
                try: _shutil_proof.copy2(src_p, dst_p)
                except Exception: pass

            proof_final_name = f'pay_proof_{uuid.uuid4().hex}.{ext}'
            proof_final_path = os.path.join(up_final, proof_final_name)

            try:
                # ===== 0) Pre-flight: validate extension / size / MAGIC BYTES =====
                # (Prevents a screenshot called "screenshot.jpg.exe" being
                # accepted by extension-only check, and also rejects truncated
                # or corrupt images that fail to render in the admin review grid).
                try:
                    _vfu_proof(file, allowed_extensions=allowed_proof_exts, max_size_mb=10)
                except _VE as _ve_proof:
                    raise ValueError(str(_ve_proof))
                try:
                    file.seek(0)
                except Exception:
                    pass

                # ===== 1) STAGE — stream + inline MD5 (single pass) =====
                proof_stage_path = os.path.join(up_stage, proof_final_name)
                _h_md5 = _hashlib_proof.md5()
                _proof_wrote = 0
                try: file.seek(0)
                except Exception: pass
                with open(proof_stage_path, 'wb') as _pfh:
                    while True:
                        _pchunk = file.read(1024 * 1024)
                        if not _pchunk:
                            break
                        _pfh.write(_pchunk)
                        _h_md5.update(_pchunk)
                        _proof_wrote += len(_pchunk)
                _proof_md5 = _h_md5.hexdigest()

                if _proof_wrote <= 0:
                    try: os.unlink(proof_stage_path)
                    except Exception: pass
                    raise ValueError('Fichye prèv la vid. Tanpri chwazi yon lòt.')
                if not _proof_md5:
                    try: os.unlink(proof_stage_path)
                    except Exception: pass
                    raise ValueError('Pa ka kalkile MD5 prèv la — done yo kòronp.')

                # ===== 2) MOVE staging → final (atomic same-FS; fallback copy+delete) =====
                try:
                    _shutil_proof.move(proof_stage_path, proof_final_path)
                except Exception as _move_err:
                    try:
                        if (os.path.exists(proof_stage_path)
                                and os.path.abspath(proof_stage_path) != os.path.abspath(proof_final_path)):
                            try:
                                _shutil_proof.copy2(proof_stage_path, proof_final_path)
                                try: os.unlink(proof_stage_path)
                                except Exception: pass
                            except Exception: pass
                    except Exception: pass
                    if not os.path.exists(proof_final_path):
                        raise ValueError(
                            f'Pa ka deplase prèv la nan dozye final. Eseye ankò. ({_move_err!r})'
                        )

                # ===== 3) BACKUP — daemon thread for large files, inline for small =====
                if up_backup and os.path.exists(proof_final_path):
                    try:
                        bk_proof_path = os.path.join(up_backup, proof_final_name)
                        if _proof_wrote > 5 * 1024 * 1024:
                            try:
                                _tbk = _thr.Thread(
                                    target=_bg_backup_proof,
                                    args=(proof_final_path, bk_proof_path),
                                    daemon=True,
                                )
                                _tbk.start()
                            except Exception:
                                try: _shutil_proof.copy2(proof_final_path, bk_proof_path)
                                except Exception: pass
                        else:
                            try: _shutil_proof.copy2(proof_final_path, bk_proof_path)
                            except Exception: pass
                    except Exception:
                        pass  # backup is best-effort

            except ValueError:
                raise
            except Exception as _fb_proof:
                # ============ FALLBACK CHAIN — direct file.save() ============
                # Anything goes wrong with staging/move (Render disk permissions,
                # cross-device move, thread spawn error, etc.): silently fall
                # back to a direct save into the final upload folder.
                try:
                    try: file.seek(0)
                    except Exception: pass
                    file.save(proof_final_path)
                    if os.path.exists(proof_final_path) and os.path.getsize(proof_final_path) > 0:
                        pass  # success via fallback
                    else:
                        raise ValueError(
                            'Pa ka sovegade prèv pèman an. Eseye ankò oswa eseye yon fichye ki pi piti.'
                        )
                except Exception as _last_proof_err:
                    raise ValueError(
                        f'Pa ka sovegade prèv la. Eseye ankò. ({_fb_proof!r})'
                    )

            filename = proof_final_name

            ad.payment_proof = filename
            # Keep 'pending': admin must flip to 'verified' manually.
            ad.payment_status = 'pending'
            db.session.commit()

            # ── ADMIN APPROVAL TRAFFIC ───────────────────────────────────────
            # The proof is on the server but `payment_status` stays 'pending' until
            # the administrator verifies it → WhatsApp + in-app alert to admin.
            try:
                from app.services.admin_approval_alerts import alert_ad_payment_proof
                alert_ad_payment_proof(ad, filename=filename)
            except Exception as _alert_err:
                current_app.logger.warning(
                    'admin payment-proof alert failed for ad %s: %s', ad.ad_id, _alert_err)

            flash(
                f'Prèv pèman an resevwa! (FRAI: {fee} Gkach = {fee_htg:.2f} HTG). '
                f'Administratè a pral verifye l pa WhatsApp epi mete estati piblisite w la ajou.',
                'success'
            )
            return redirect(url_for('auth.my_ads'))

        except ValueError as e:
            flash(str(e), 'error')
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f'upload_payment failed ad_id={ad_id}: {e}')
            flash('Erè pandan w ap telechaje prèv pèman an. Reeseye.', 'error')

    return render_template(
        'upload_payment.html',
        ad=ad,
        fee_gkach=fee,
        fee_htg=fee_htg,
    )


@main_bp.route('/upload_gkach_approval/<request_id>', methods=['GET', 'POST'])
@limiter.limit('5 per hour', methods=['POST'])
def upload_gkach_approval(request_id):
    """Upload payment proof for Gkach request"""
    from app.models.user_gkach import UserGkach
    from app import db
    from app.services.gkach_proof_service import save_gkach_proof
    import os
    
    if request.method == 'POST':
        try:
            # Find account with this request
            accounts = UserGkach.query.all()
            import json
            found_account = None
            target_request = None
            
            for account in accounts:
                if not account.gkach_requests or account.gkach_requests == '[]':
                    continue
                requests_list = json.loads(account.gkach_requests)
                for req in requests_list:
                    if req.get('request_id') == request_id:
                        found_account = account
                        target_request = req
                        break
                if found_account:
                    break
            
            if not found_account or not target_request:
                flash('Demann sa a pa jwenn.', 'danger')
                return redirect(url_for('main.achte_gkach'))
            
            # Save uploaded file
            if 'document' not in request.files:
                flash('Veuillez sélectionner un fichier.', 'danger')
                return redirect(request.url)
            
            file = request.files['document']
            if file.filename == '':
                flash('Veuillez sélectionner un fichier.', 'danger')
                return redirect(request.url)
            
            if file:
                try:
                    filename = save_gkach_proof(file, max_size_mb=10)
                except ValidationError as upload_error:
                    flash(str(upload_error), 'danger')
                    return redirect(request.url)
                
                # Update request with document
                requests_list = json.loads(found_account.gkach_requests)
                for i, req in enumerate(requests_list):
                    if req.get('request_id') == request_id:
                        requests_list[i]['document'] = filename
                        break
                
                found_account.gkach_requests = json.dumps(requests_list)
                db.session.commit()

                # ── ADMIN APPROVAL TRAFFIC ───────────────────────────────────
                # The recharge stays 'pending' until the admin verifies this
                # proof and credits the wallet → WhatsApp + in-app admin alert.
                try:
                    from app.services.admin_approval_alerts import alert_recharge_request
                    alert_recharge_request(
                        found_account.user_whatsapp,
                        target_request.get('amount'),
                        request_id=request_id,
                        currency=target_request.get('currency', 'HTG'),
                        payment_method=target_request.get('payment_method', 'moncash'),
                    )
                except Exception as _alert_err:
                    current_app.logger.warning('gkach proof approval alert failed: %s',
                                               _alert_err)

                flash('Prèv pèman an telechaje avèk siksè!', 'success')
                return redirect(url_for('main.index'))
        
        except Exception as e:
            db.session.rollback()
            current_app.logger.error(f"Error uploading gkach proof: {e}")
            flash('Erè pandan telechajman prèv pèman an.', 'danger')
    
    return render_template('upload_gkach_approval.html', request_id=request_id)


@main_bp.route('/api/gkach_rate')
def api_gkach_rate():
    """Get current Gkach exchange rate"""
    from flask import current_app
    rate = current_app.config.get('GKACH_TO_HTG_RATE', 1.2)
    return jsonify({'rate': rate})


def _ad_referral_context(ad_id):
    """Resolve a per-AD referral link for ``view_ad``.

    * pays the sharer for a unique logged-in click,
    * stores last-click attribution so a later purchase credits the sharer,
    * remembers a referral seen while logged out (session fallback),
    * builds the current viewer's own signed share link.

    Never raises: a broken referral must never break the ad page.
    """
    ctx = {
        'ad_share_url': None,
        'source_ref': None,
        'referral_owner': None,
        'device_to_set': None,
    }
    try:
        from flask import session as _session
        from app import db as _db
        from app.models.user import User as _User
        from app.services.ad_reward_service import AdRewardService

        ref_token = (request.args.get('ref') or '').strip()
        source_ref = ref_token or None
        referrer_id = AdRewardService.read_token(ref_token, ad_id) if ref_token else None

        # A visitor clicked a referral link while logged out: remember it so the
        # click still counts once they log in and come back to the ad.
        if referrer_id is None and not ref_token:
            pending = _session.get('pending_ad_ref') or {}
            if isinstance(pending, dict) and pending.get('ad_id') == ad_id:
                source_ref = pending.get('ref')
                referrer_id = AdRewardService.read_token(source_ref, ad_id)
        elif referrer_id is not None and not current_user.is_authenticated:
            _session['pending_ad_ref'] = {'ad_id': ad_id, 'ref': ref_token}

        if referrer_id is not None:
            try:
                referrer = _db.session.get(_User, int(referrer_id))
            except (TypeError, ValueError):
                referrer = None
            if referrer and getattr(referrer, 'is_active', False) and referrer.whatsapp:
                ctx['referral_owner'] = referrer
                viewer = current_user.whatsapp if current_user.is_authenticated else None
                if viewer and viewer != referrer.whatsapp:
                    device_id = None
                    try:
                        from app.routes.share import (
                            _get_or_create_device_id, _sign_device_id,
                        )
                        device_id = _get_or_create_device_id()
                        ctx['device_to_set'] = _sign_device_id(device_id)
                    except Exception:
                        device_id = None
                    try:
                        AdRewardService.track_click(
                            ad_id,
                            referrer.whatsapp,
                            viewer,
                            clicker_ip=request.remote_addr or '',
                            clicker_device=device_id,
                        )
                    except Exception:
                        _db.session.rollback()
                    try:
                        AdRewardService.set_attribution(
                            ad_id, viewer, referrer.whatsapp)
                    except Exception:
                        _db.session.rollback()

        if current_user.is_authenticated and getattr(current_user, 'whatsapp', None):
            try:
                ctx['ad_share_url'] = AdRewardService.share_url(
                    ad_id, current_user.id, external=True)
            except Exception:
                ctx['ad_share_url'] = None
        ctx['source_ref'] = source_ref
    except Exception:
        current_app.logger.exception('ad referral context failed ad=%s', ad_id)
    return ctx


@main_bp.route('/ad/<ad_id>')
def view_ad(ad_id):
    """View individual ad details (public route)."""
    try:
        # BUGFIX: increment views FIRST, then read the fresh dict so the page
        # shows the updated count (previously the stale pre-increment count was
        # rendered because get_ad() was called before increment_views()).
        AdService.increment_views(ad_id)
        ad = AdService.get_ad(ad_id)
        # wa.me click-to-chat with the ad owner/seller (None for own ads or when
        # the ad has no usable number, so the template never shows a broken link).
        from app.services.notification_service import NotificationService
        contact_url = NotificationService.ad_contact_link(
            ad,
            viewer_whatsapp=(current_user.whatsapp if current_user.is_authenticated else None),
            page_url=url_for('main.view_ad', ad_id=ad_id, _external=True),
        )
        referral_ctx = _ad_referral_context(ad_id)
        response = make_response(render_template(
            'ad_detail.html',
            ad=ad,
            contact_url=contact_url,
            current_user=current_user,
            ad_share_url=referral_ctx['ad_share_url'],
            source_ref=referral_ctx['source_ref'],
            referral_owner=referral_ctx['referral_owner'],
            ad_click_reward=int(current_app.config.get('GKACH_AD_CLICK_REWARD', 1) or 0),
            ad_share_reward=int(current_app.config.get('GKACH_AD_SHARE_REWARD', 1) or 0),
            ad_purchase_reward=int(current_app.config.get('GKACH_AD_PURCHASE_REWARD', 10) or 0),
            ad_purchase_pct=int(current_app.config.get('GKACH_AD_PURCHASE_PCT', 5) or 0),
        ))
        if referral_ctx.get('device_to_set'):
            response.set_cookie(
                'g2y_device',
                referral_ctx['device_to_set'],
                max_age=60 * 60 * 24 * 365,
                httponly=True,
                samesite='Lax',
                secure=request.is_secure,
            )
        return response
    except Exception as e:
        current_app.logger.error(f"view_ad failed for ad_id={ad_id}: {e}")
        flash('Piblisite sa a pa jwenn.', 'error')
        return render_template('index.html', posts=[], marketplace_ads=[], current_user=current_user)


@main_bp.route('/submit_ad', methods=['GET', 'POST'])
@login_required
def submit_ad():
    """Submit a new ad/post.

    Frontend (submit_ad.html) provides:
      - `price_gourdes` : the HTG value the user types in (if ad_type == 'sell')
      - `price_gkach`   : a hidden input, updated from HTG by client-side JS
                          (falls back to `0` if JS is disabled / errors / client
                          rate-mismatch).
    Backend therefore MUST recompute `price_gkach` from `price_gourdes`
    using the authoritative app rate GKACH_TO_HTG_RATE whenever ad_type=sell
    and the hidden input is still zero. Also enforces required-field guards
    that match the HTML5 `required` attributes so submit never fails silently
    when someone bypasses client-side validation.
    """
    from app.services.ad_service import AdService
    from app.utils.validators import sanitize_text, validate_url, ValidationError
    import os
    import uuid
    from flask import flash, redirect, url_for
    
    if request.method == 'POST':
        try:

            whatsapp = current_user.whatsapp
            media_type = request.form.get('media_type', 'images')
            ad_type = request.form.get('ad_type', 'publish')
            title = sanitize_text(request.form.get('title', ''))
            description = sanitize_text(request.form.get('description', ''))
            # #region debug-point V:submit_ad entry (H1 H4 H5)
            _dbg_vlog('H1', f'submit_ad POST entry media_type={media_type} ad_type={ad_type}',
                     {'media_type': media_type, 'ad_type': ad_type, 'user_whatsapp': whatsapp,
                      'title_len': len(title), 'desc_len': len(description)},
                     location='main.py:submit_ad:entry')
            # #endregion
            try:
                video_file_in = request.files.get('video') if media_type == 'video' else None
                if video_file_in and video_file_in.filename:
                    video_file_in.seek(0, 2)
                    vsz = video_file_in.tell()
                    video_file_in.seek(0)
                else:
                    vsz = 0
            except Exception:
                vsz = None
            _dbg_vlog('H1', f'submit_ad payload sizes: video_bytes={vsz}',
                     {'video_bytes': vsz}, location='main.py:submit_ad:payload-size')

            # Price handling: prefer the server-computed value so we don't
            # depend on the client-side hidden-input update.
            price_gourdes_raw = (request.form.get('price_gourdes') or '').strip() or '0'
            try:
                price_gourdes = float(price_gourdes_raw) if ad_type == 'sell' else 0.0
            except (ValueError, TypeError):
                price_gourdes = 0.0
            price_gkach_form = (request.form.get('price_gkach') or '').strip() or '0'
            try:
                price_gkach = int(price_gkach_form)
            except (ValueError, TypeError):
                price_gkach = 0
            if ad_type == 'sell' and price_gkach <= 0 and price_gourdes > 0:
                rate = float(current_app.config.get('GKACH_TO_HTG_RATE', 1.2) or 1.2)
                try:
                    price_gkach = int(round(float(price_gourdes) / rate))
                except Exception:
                    price_gkach = 0

            category = sanitize_text(request.form.get('category', '')) or 'other'

            # Quantity (inventory) — only meaningful for ad_type == 'sell'.
            # Enforce server-side: min 1, integer. Fallback 1 if missing/invalid
            # so JS-bypassed submit still produces a valid sell ad (single item).
            quantity_raw = (request.form.get('quantity') or '').strip() or '1'
            try:
                quantity = int(quantity_raw)
            except (ValueError, TypeError):
                quantity = 1
            if ad_type == 'sell' and quantity < 1:
                quantity = 1
            elif ad_type != 'sell':
                quantity = 0

            # Back-end required-field guards (matches the HTML5 `required`).
            if not title or not title.strip():
                raise ValidationError('Tanpri ekri yon tit pou piblisite w la.')

            # Guard: only media types the template + route actually handle.
            # AdService also allows 'text' but no UI supports it; block early
            # so someone bypassing client-side JS can't silently create a
            # media-less ad that looks broken.
            if media_type not in ('images', 'video', 'url'):
                raise ValidationError(
                    'Tip medya envalid. Chwazi nan 3 Imaj, 1 Videyo, oswa Lien Videyo.'
                )

            # Description guard: for media_type='url', description TEXT is optional
            # because the external_url itself is always stored inside description
            # (combined: URL + "\n\n" + text). So the guard only fires if:
            #   - NOT url type AND text description empty  OR
            #   - url type AND no external_url was provided (will be caught in url branch too but keep belt+braces)
            _has_url_fallback = (
                media_type == 'url' and
                bool((request.form.get('external_url') or '').strip())
            )
            if (not description or not description.strip()) and not _has_url_fallback:
                raise ValidationError('Tanpri ekri yon deskripsyon pou piblisite w la.')
            if ad_type == 'sell' and price_gkach <= 0:
                raise ValidationError('Tanpri mete yon pri val pou piblisite sa a (VANN bezwen pri).')
            if ad_type == 'sell' and (quantity is None or quantity < 1):
                raise ValidationError('Tanpri mete kantite ki disponib (minimòm 1).')
            accept_terms = request.form.get('accept_terms', '')
            if str(accept_terms).lower() not in ('on', 'true', '1', 'yes', 'oui'):
                raise ValidationError(
                    "Ou dwe li epi aksepte Kondisyon ak Règleman anvan ou soumèt."
                )

            # Upload folders: resolve robustly.
            #
            # THREE-LAYER PERSISTENCE (belt + suspenders + harness),
            # **ULTRA-FAST + ULTRA-GRACEFUL**:
            #   1. STAGING_UPLOAD_FOLDER → raw bytes land here FIRST
            #   2. UPLOAD_FOLDER (FINAL) → moved here AFTER checks (what PostgreSQL stores)
            #   3. BACKUP_UPLOAD_FOLDER → shutil.copy2 mirror (background thread for big files)
            #
            # PERFORMANCE FIX vs earlier version:
            #   - MD5 is computed INLINE WHILE writing staging bytes
            #     (NO SECOND FULL RE-READ OF 21MB+ VIDEOS on slow Render disk)
            #   - Paths: DON'T re-join with root_path/.. when config path IS ALREADY ABSOLUTE
            #     (that double-join was harmless but wasteful + wrong for Windows abs paths)
            #   - Backup on files > 5 MB: runs in a background daemon thread so the
            #     HTTP response does NOT wait on a second 21MB copy on slow Render disk
            #     (this alone was a primary cause of Render 30s → ERR_CONNECTION_ABORTED).
            #   - **FALLBACK CHAIN**: ANY exception in staging/backup layers →
            #     we fall back to the DIRECT classic file.save(UPLOAD_FOLDER) path.
            #     We NEVER let persistence infra crash a user upload.

            def _resolve_upload_dir(key_env, fallback_rel):
                raw = current_app.config.get(key_env)
                if raw and os.path.isabs(raw):
                    return os.path.abspath(raw)
                # env-var overridden explicitly, or relative path — resolve vs project root
                candidate = raw or fallback_rel
                if os.path.isabs(candidate):
                    return os.path.abspath(candidate)
                return os.path.abspath(os.path.join(current_app.root_path, '..', candidate))

            upload_folder = _resolve_upload_dir('UPLOAD_FOLDER', os.path.join('static', 'uploads'))
            staging_folder = _resolve_upload_dir('STAGING_UPLOAD_FOLDER', os.path.join('instance', 'uploads_staging'))
            backup_folder = _resolve_upload_dir('BACKUP_UPLOAD_FOLDER', os.path.join('instance', 'uploads_backup'))
            try:
                os.makedirs(upload_folder, exist_ok=True)
            except Exception:
                pass
            try:
                os.makedirs(staging_folder, exist_ok=True)
            except Exception:
                staging_folder = upload_folder  # graceful fallback
            try:
                os.makedirs(backup_folder, exist_ok=True)
            except Exception:
                backup_folder = None  # backup is optional

            import threading as _thr

            def _bg_backup_copy(src_path, dst_path):
                """Daemon-thread backup so Render HTTP 30s timeout is not hit."""
                try:
                    import shutil as _shutil_bg
                    _shutil_bg.copy2(src_path, dst_path)
                except Exception:
                    pass  # backup is best-effort

            def _stage_and_persist_upload(file_storage, ext_expected, label='file', allowed_exts=None):
                """Stage file, inline MD5 while saving, move → final, backup in bg if large.

                **Guaranteed to never raise a non-ValidationError that would crash the upload**.
                On ANY I/O / disk failure → falls back to the classic direct save into
                upload_folder (the pre-persistence behaviour).

                NEW (security + data integrity): runs validate_file_upload() BEFORE
                writing any bytes so extension, file size AND magic number bytes are
                all validated (blocks .php.jpg rename attacks, truncated/corrupt files,
                and double-extension executables)."""
                import shutil as _shutil
                import hashlib as _hashlib
                from app.utils.validators import validate_file_upload as _vfu
                if not file_storage or not file_storage.filename:
                    raise ValidationError(f'Fichye {label} a manke.')

                # ===== SECURITY: validate extension, size, AND magic number bytes =====
                # (Prevents .php renamed to .jpg, truncated videos, corrupt images,
                # double-extension executable uploads like invoice.pdf.exe).
                if allowed_exts is None:
                    # Union of all globally-allowed upload types; magic-number check
                    # catches mismatches.  Payment proof also allows PDF.
                    _cfg_img = set(current_app.config.get('ALLOWED_IMAGE_EXTENSIONS', set())) or {'png','jpg','jpeg','gif','webp'}
                    _cfg_vid = set(current_app.config.get('ALLOWED_VIDEO_EXTENSIONS', set())) or {'mp4','avi','mov','mkv','webm'}
                    _cfg_doc = set(current_app.config.get('ALLOWED_DOCUMENT_EXTENSIONS', set())) or {'pdf'}
                    allowed_exts = _cfg_img | _cfg_vid | _cfg_doc
                try:
                    # Returns a secure filename (we ignore it — we use uuid names).
                    # The important part: it raises ValidationError for any bad file.
                    # (Werkzeug's MAX_CONTENT_LENGTH already catches 100MB+ request
                    # bodies at the HTTP layer and triggers the 413 redirect handler;
                    # this 200MB ceiling is a belt-and-suspenders second guard).
                    _ = _vfu(file_storage, allowed_extensions=allowed_exts, max_size_mb=200)
                except ValidationError:
                    raise
                except Exception as _ve:
                    # Wrap non-ValidationError exceptions so the outer try/except
                    # fallback chain doesn't silently swallow a real attack signal.
                    raise ValidationError(
                        f'Fichye {label} a pa valab (envalid oswa korompì): {_ve!r}'
                    )
                try:
                    file_storage.seek(0)
                except Exception:
                    pass

                final_name = f'{uuid.uuid4().hex}.{ext_expected.lower()}'
                final_path = os.path.join(upload_folder, final_name)

                # ============ FAST PATH 1) — stream + inline MD5 = 1 pass over the bytes ============
                try:
                    stage_path = os.path.join(staging_folder, final_name)
                    _h = _hashlib.md5()
                    _total_written = 0
                    try:
                        file_storage.seek(0)
                    except Exception:
                        pass
                    with open(stage_path, 'wb') as _sfh:
                        while True:
                            _chunk = file_storage.read(1024 * 1024)  # 1 MB chunks, streamed
                            if not _chunk:
                                break
                            _sfh.write(_chunk)
                            _h.update(_chunk)
                            _total_written += len(_chunk)
                    _md5_digest = _h.hexdigest()
                    stage_bytes = _total_written

                    if stage_bytes <= 0:
                        try:
                            os.unlink(stage_path)
                        except Exception:
                            pass
                        raise ValidationError(f'Fichye {label} a vid. Tanpri chwazi yon lòt.')
                    if not _md5_digest:
                        try:
                            os.unlink(stage_path)
                        except Exception:
                            pass
                        raise ValidationError(
                            f'Pa ka kalkile MD5 fichye {label} a — done yo kòronp.'
                        )

                    # ============ 2) move staging → final (atomic on same FS / disk Render) ============
                    try:
                        _shutil.move(stage_path, final_path)
                    except Exception as _e_move:
                        try:
                            if (
                                os.path.exists(stage_path)
                                and os.path.abspath(stage_path) != os.path.abspath(final_path)
                            ):
                                try:
                                    _shutil.copy2(stage_path, final_path)
                                    try:
                                        os.unlink(stage_path)
                                    except Exception:
                                        pass
                                except Exception:
                                    pass
                        except Exception:
                            pass
                        if not os.path.exists(final_path):
                            raise ValidationError(
                                f'Pa ka deplase fichye {label} a nan dosye final. Eseye ankò.'
                                f' ({_e_move!r})'
                            )

                    # ============ 3) Backup mirror — bg thread for > 5 MB, else inline ============
                    if backup_folder and os.path.exists(final_path):
                        try:
                            backup_path = os.path.join(backup_folder, final_name)
                            if stage_bytes > 5 * 1024 * 1024:
                                # Large files (videos): don't block the HTTP response.
                                # This single change fixes the Render 30s → ERR_CONNECTION_ABORTED.
                                try:
                                    t = _thr.Thread(
                                        target=_bg_backup_copy,
                                        args=(final_path, backup_path),
                                        daemon=True,
                                    )
                                    t.start()
                                except Exception:
                                    # Thread spawn failed (unusual): best effort, try inline tiny.
                                    try:
                                        _shutil.copy2(final_path, backup_path)
                                    except Exception:
                                        pass
                            else:
                                # Small images: inline copy is fine (<<1s).
                                try:
                                    _shutil.copy2(final_path, backup_path)
                                except Exception:
                                    pass
                        except Exception:
                            pass  # backup is belt+suspenders, never a hard failure

                    _dbg_vlog('H1', f'upload persist-3l ok — {label}={final_name} bytes={stage_bytes}',
                             {'filename': final_name, 'label': label,
                              'bytes': stage_bytes, 'md5_prefix': _md5_digest[:8],
                              'final_exists': os.path.exists(final_path)},
                             location='main.py:submit_ad:stage_and_persist')
                    return final_name
                except ValidationError:
                    raise  # re-raise explicit user-facing validation errors cleanly
                except Exception as _e_fallback:
                    # ============= FALLBACK CHAIN — any persistence/permission error → OLD DIRECT SAVE =============
                    try:
                        try:
                            file_storage.seek(0)
                        except Exception:
                            pass
                        file_storage.save(final_path)
                        if os.path.exists(final_path) and os.path.getsize(final_path) > 0:
                            _dbg_vlog('H1',
                                     f'upload FALLBACK ok (staging failed {_e_fallback!r}) — {label}={final_name}',
                                     {'filename': final_name, 'label': label,
                                      'bytes': os.path.getsize(final_path),
                                      'fallback_reason': str(_e_fallback)[:80]},
                                     location='main.py:submit_ad:stage_and_persist:fallback')
                            return final_name
                    except Exception as _e_last:
                        pass
                    # Could not save even via direct path: hard error
                    raise ValidationError(
                        f'Pa ka sovegade fichye {label} a. Eseye ankò oswa eseye yon fichye ki pi piti.'
                        f' ({_e_fallback!r})'
                    )

            images = []
            video = None

            if media_type == 'images':
                for i in range(1, 4):
                    file = request.files.get(f'image_{i}')
                    if file and file.filename:
                        ext = (
                            file.filename.rsplit('.', 1)[-1].lower()
                            if '.' in file.filename else 'jpg'
                        )
                        filename = _stage_and_persist_upload(file, ext, label=f'imaj{i}')
                        images.append(filename)
                if not images:
                    raise ValidationError('Tanpri telechaje omwen yon imaj.')

            elif media_type == 'video':
                file = request.files.get('video')
                if file and file.filename:
                    ext = (
                        file.filename.rsplit('.', 1)[-1].lower()
                        if '.' in file.filename else 'mp4'
                    )
                    allowed_video_ext = current_app.config.get('ALLOWED_VIDEO_EXTENSIONS', {'mp4','avi','mov','mkv','webm'})
                    if ext not in allowed_video_ext:
                        raise ValidationError(
                            f'Tip videyo a pa aksepte. Aksepte sèlman: {", ".join(sorted(allowed_video_ext)).upper()}.'
                        )
                    # Video size pre-check: use the already-buffered werkzeug stream length if available.
                    _video_pre_bytes = None
                    try:
                        file.seek(0, 2)
                        _video_pre_bytes = file.tell()
                        file.seek(0)
                    except Exception:
                        _video_pre_bytes = None
                    if _video_pre_bytes is not None:
                        max_bytes = int(current_app.config.get('MAX_CONTENT_LENGTH', 100*1024*1024))
                        if _video_pre_bytes > max_bytes:
                            raise ValidationError(
                                f'Videyo a twò gwo (≈{round(_video_pre_bytes/1024/1024,1)} MB).'
                                f' Maksimòm otorize: {max_bytes//1024//1024} MB.'
                            )
                    filename = _stage_and_persist_upload(file, ext, label='videyo')
                    video = filename
                    _dbg_vlog('H1', f'video upload saved: {filename} ext={ext}',
                             {'filename': filename, 'ext': ext,
                              'dest_exists': os.path.exists(os.path.join(upload_folder, filename))},
                             location='main.py:submit_ad:video-saved')
                else:
                    raise ValidationError('Tanpri telechaje yon videyo.')

            elif media_type == 'url':
                external_url_raw = (request.form.get('external_url') or '').strip()
                if not external_url_raw:
                    raise ValidationError(
                        'Tanpri kole lien videyo a (YouTube, TikTok, Vimeo, Facebook, Instagram Reels).'
                    )
                try:
                    external_url_validated = validate_url(external_url_raw)
                except ValidationError:
                    raise ValidationError(
                        'Lien videyo a pa valab. Li dwe kòmanse ak https:// oswa http:// '
                        '(egzanp: https://youtube.com/watch?v=XYZ).'
                    )
                combined_description = external_url_validated
                if description and description.strip() and description.strip().lower() != external_url_validated.lower():
                    combined_description = external_url_validated + "\n\n" + description.strip()
                description = combined_description
                _dbg_vlog('H1', f'URL media validated ok len_url={len(external_url_validated)}',
                         {'external_url': external_url_validated,
                          'desc_len': len(description or ''),
                          'platforms_detected': [
                              p for p, has in (
                                  ('youtube', 'youtube' in external_url_validated.lower() or 'youtu.be' in external_url_validated.lower()),
                                  ('vimeo', 'vimeo' in external_url_validated.lower()),
                                  ('tiktok', 'tiktok' in external_url_validated.lower()),
                                  ('instagram', 'instagram' in external_url_validated.lower() or 'instagr.am' in external_url_validated.lower()),
                                  ('facebook', 'facebook' in external_url_validated.lower() or 'fb.watch' in external_url_validated.lower()),
                              ) if has
                          ]},
                         location='main.py:submit_ad:url-media-ok')

            # Final server-side length guards — matches AdService thresholds so
            # we surface friendly Creole errors instead of the generic French/raw
            # ValidationError text from the service layer.
            if len(title) < 3:
                raise ValidationError('Tit piblisite a dwe gen omwen 3 karaktè.')
            if len(description) < 10:
                raise ValidationError('Deskripsyon piblisite a dwe gen omwen 10 karaktè.')

            ad = AdService.create_ad(
                user_whatsapp=whatsapp,
                title=title,
                description=description,
                media_type=media_type,
                images=','.join(images) if images else None,
                video=video,
                ad_type=ad_type,
                price_gkach=price_gkach,
                category=category,
                quantity=quantity
            )
            _dbg_vlog('H1', f'create_ad SUCCESS ad_id={ad.ad_id} video={bool(video)} images_cnt={len(images)}',
                     {'ad_id': getattr(ad, 'ad_id', None), 'media_type': media_type,
                      'ad_type': ad_type, 'video': video, 'images_cnt': len(images),
                      'publish_fee_gkach': getattr(ad, 'publish_fee_gkach', None)},
                     location='main.py:submit_ad:create_ad-success')
            # Apply fixed publication fee (1000 Gkach) for every new ad so the
            # admin panel + upload_payment page display it.
            try:
                from app import db as _db
                ad.publish_fee_gkach = ADS_PUBLISH_FEE
                _db.session.commit()
            except Exception:
                from app import db as _db2
                _db2.session.rollback()

            flash(
                f'Piblisite soumèt avèk siksè! Ou dwe PEYE {ADS_PUBLISH_FEE} Gkach '
                f'(≈ {round(float(ADS_PUBLISH_FEE) * float(current_app.config.get("GKACH_TO_HTG_RATE",1.2) or 1.2), 2):.2f} HTG) '
                f'pou ADMIN ka aksepte l epi li afiche nan mache a.',
                'success'
            )
            return redirect(url_for('main.upload_payment', ad_id=ad.ad_id))

        except ValidationError as e:
            _dbg_vlog('H5', f'submit_ad ValidationError: {str(e)}',
                     {'error': str(e), 'media_type': request.form.get('media_type','?')},
                     location='main.py:submit_ad:validation-error')
            flash(str(e), 'error')
        except Exception as e:
            import traceback as _tb2
            _dbg_vlog('H1', f'submit_ad FATAL exception {type(e).__name__}: {str(e)}',
                     {'error': str(e), 'traceback': _tb2.format_exc()[:1200]},
                     location='main.py:submit_ad:fatal-exception')
            current_app.logger.error(f"submit_ad failed: {e}\n{_tb2.format_exc()}")
            if isinstance(e, OverflowError) or ('Maximum ' in str(e) and 'content length' in str(e).lower()) or 'RequestEntityTooLarge' in type(e).__name__:
                flash('Fichye a twò gwo. Maksimòm otorize: 100MB pou videyo. Tanpri chwazi yon pi piti.', 'error')
            else:
                flash('Erè pandan soumèt piblisite a.', 'error')
    
    return render_template('submit_ad.html')


@main_bp.route('/api/posts/preview-url', methods=['GET'])
def preview_url():
    """Preview URL metadata for auto-display (GET + query param = no CSRF / idempotent).
    YouTube shortcut: returns metadata instantly without external fetch.
    """
    from app.utils.validators import validate_url, ValidationError, sanitize_text
    import requests
    from bs4 import BeautifulSoup
    import re

    try:
        url = request.args.get('url', '').strip()

        # Validate and sanitize URL
        url = validate_url(url)

        # Check for YouTube URLs (short-circuit: no external HTTP needed)
        youtube_regex = r'(?:youtube\.com\/(?:watch\?v=|shorts\/|embed\/)|youtu\.be\/)([a-zA-Z0-9_-]{11})'
        youtube_match = re.search(youtube_regex, url)

        if youtube_match:
            video_id = youtube_match.group(1)
            return jsonify({
                'success': True,
                'metadata': {
                    'title': 'YouTube Video',
                    'description': '',
                    'image': f'https://img.youtube.com/vi/{video_id}/maxresdefault.jpg',
                    'site_name': 'YouTube',
                    'url': url,
                    'type': 'youtube',
                    'video_id': video_id,
                    'embed_url': f'https://www.youtube.com/embed/{video_id}?autoplay=1&mute=1&playsinline=1&rel=0&enablejsapi=1&modestbranding=1'
                }
            })

        # Fetch URL content for non-YouTube URLs
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'
        }

        response = requests.get(url, headers=headers, timeout=8)
        response.raise_for_status()

        soup = BeautifulSoup(response.content, 'html.parser')

        # Extract metadata
        metadata = {
            'title': '',
            'description': '',
            'image': '',
            'site_name': '',
            'url': url,
            'type': 'link'
        }

        # Try to get Open Graph tags first
        og_title = soup.find('meta', property='og:title')
        if og_title:
            metadata['title'] = og_title.get('content', '')

        og_description = soup.find('meta', property='og:description')
        if og_description:
            metadata['description'] = og_description.get('content', '')

        og_image = soup.find('meta', property='og:image')
        if og_image:
            metadata['image'] = og_image.get('content', '')

        og_site_name = soup.find('meta', property='og:site_name')
        if og_site_name:
            metadata['site_name'] = og_site_name.get('content', '')

        # Fallback to regular tags if no OG tags
        if not metadata['title']:
            title_tag = soup.find('title')
            if title_tag:
                metadata['title'] = title_tag.get_text()

        if not metadata['description']:
            desc_tag = soup.find('meta', attrs={'name': 'description'})
            if desc_tag:
                metadata['description'] = desc_tag.get('content', '')

        # Extract domain for site_name if still missing
        if not metadata['site_name']:
            domain_match = re.search(r'https?://([^/]+)', url)
            if domain_match:
                metadata['site_name'] = domain_match.group(1)

        # Clean up the data
        metadata['title'] = sanitize_text(metadata['title'], max_length=100) or 'Pa gen tit'
        metadata['description'] = sanitize_text(metadata['description'], max_length=200) or 'Pa gen deskripsyon'

        return jsonify({
            'success': True,
            'metadata': metadata
        })

    except ValidationError as e:
        return jsonify({'success': False, 'message': str(e)}), 400
    except requests.RequestException as e:
        return jsonify({'success': False, 'message': 'Pa ka aksede URL la (verifye koneksyon ou).'}), 400
    except Exception as e:
        current_app.logger.error(f"Error previewing URL: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan preview URL'}), 500


@main_bp.route('/qr')
def qr_code():
    """QR Code page to scan and launch the app"""
    # Detect the app URL from the request
    host = flask_req.host
    scheme = flask_req.scheme
    app_url = f"{scheme}://{host}"
    return render_template('qr_code.html', app_url=app_url)


@main_bp.route('/demo')
def demo():
    """Demo page with autoplay video"""
    host = flask_req.host
    scheme = flask_req.scheme
    app_url = f"{scheme}://{host}"
    video_url = url_for('static', filename='glory2yahpub_demo.mp4')
    return render_template('demo.html', app_url=app_url, video_url=video_url)


# ═══════════════════════════════════════════════════════════════════════
# NOTIFICATIONS REST API
# Central endpoints used by the in-app notification centre + Web Push UI.
# ═══════════════════════════════════════════════════════════════════════

@main_bp.route('/api/notifications/unread-count')
@login_required
def api_notifications_unread_count():
    """Return the current unread badge number (fast, lightweight)."""
    try:
        from app.services.notification_hub import NotificationHub
        count = NotificationHub.get_unread_count(current_user.id)
        return jsonify({'success': True, 'unread_count': int(count)})
    except Exception as e:
        current_app.logger.error(f"unread_count failed: {e}")
        return jsonify({'success': False, 'unread_count': 0}), 500


@main_bp.route('/api/notifications')
@login_required
def api_notifications_list():
    """Paginated list of the authenticated user's notifications.

    Query params:
        page (int)       — default 1
        per_page (int)   — default 20 (max 50)
        unread_only (bool) — only return unread rows when truthy
        category (str)   — filter by category slug
    """
    try:
        from app.services.notification_hub import NotificationHub
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 20, type=int)
        unread_only = request.args.get('unread_only', '').lower() in ('1', 'true', 'yes')
        category = (request.args.get('category') or '').strip() or None

        result = NotificationHub.get_notifications(
            user_id=current_user.id,
            page=page,
            per_page=per_page,
            unread_only=unread_only,
            category=category,
        )
        return jsonify({'success': True, **result})
    except Exception as e:
        current_app.logger.error(f"notifications list failed: {e}")
        return jsonify({'success': False, 'items': [], 'unread_count': 0}), 500


@main_bp.route('/api/notifications/<int:notif_id>/read', methods=['POST'])
@login_required
def api_notification_mark_read(notif_id):
    """Mark a single notification as read (ownership-checked)."""
    try:
        from app.services.notification_hub import NotificationHub
        ok = NotificationHub.mark_as_read(notif_id, current_user.id)
        return jsonify({
            'success': bool(ok),
            'unread_count': NotificationHub.get_unread_count(current_user.id),
        })
    except Exception as e:
        current_app.logger.error(f"mark_read failed notif={notif_id}: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan aktyalizasyon lekti.'}), 500


@main_bp.route('/api/notifications/read-all', methods=['POST'])
@login_required
def api_notifications_read_all():
    """Bulk mark-everything-as-read; returns rows updated."""
    try:
        from app.services.notification_hub import NotificationHub
        category = (request.args.get('category') or '').strip() or None
        data = request.get_json(silent=True) or {}
        category = category or (data.get('category') if isinstance(data, dict) else None)

        updated = NotificationHub.mark_all_as_read(current_user.id, category=category)
        return jsonify({
            'success': True,
            'updated': int(updated or 0),
            'unread_count': NotificationHub.get_unread_count(current_user.id),
        })
    except Exception as e:
        current_app.logger.error(f"read_all failed: {e}")
        return jsonify({'success': False, 'updated': 0}), 500


@main_bp.route('/api/notifications/<int:notif_id>', methods=['DELETE'])
@login_required
def api_notification_delete(notif_id):
    """Delete a single owned notification."""
    try:
        from app.services.notification_hub import NotificationHub
        ok = NotificationHub.delete_notification(notif_id, current_user.id)
        return jsonify({
            'success': bool(ok),
            'unread_count': NotificationHub.get_unread_count(current_user.id),
        })
    except Exception as e:
        current_app.logger.error(f"delete_notification failed notif={notif_id}: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan sipresyon notifikasyon an.'}), 500


@main_bp.route('/api/notifications/preferences', methods=['GET'])
@login_required
def api_notifications_preferences_get():
    """Fetch the current user's notification preferences."""
    try:
        from app.services.notification_hub import NotificationHub
        from app.services.notification_templates import default_categories, CATEGORY_LABELS
        pref = NotificationHub.get_or_create_preferences(current_user.id)
        data = pref.to_dict()
        data['categories'] = dict(default_categories(), **(data.get('categories') or {}))
        lang = data.get('language') or 'ht'
        data['category_labels'] = {
            k: (labels.get(lang) or labels.get('ht') or k)
            for k, labels in CATEGORY_LABELS.items()
        }
        return jsonify({'success': True, 'preferences': data})
    except Exception as e:
        current_app.logger.error(f"get preferences failed: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan chaj paramèt yo.'}), 500


@main_bp.route('/api/notifications/preferences', methods=['PUT', 'POST'])
@login_required
def api_notifications_preferences_update():
    """Update the user's notification preferences (partial update)."""
    try:
        from app import db
        from app.services.notification_hub import NotificationHub
        from app.services.notification_templates import SUPPORTED_LANGS

        data = request.get_json(silent=True) or request.form.to_dict()
        if not isinstance(data, dict):
            return jsonify({'success': False, 'message': 'Fòma done envalid.'}), 400

        pref = NotificationHub.get_or_create_preferences(current_user.id)
        changed = False

        for bool_key in ('push_enabled', 'realtime_enabled', 'sound_enabled'):
            if bool_key in data:
                v = data[bool_key]
                new_val = (v is True) or (str(v).lower() in ('1', 'true', 'yes', 'on'))
                if getattr(pref, bool_key) != new_val:
                    setattr(pref, bool_key, new_val)
                    changed = True

        if 'language' in data:
            new_lang = str(data['language']).lower()[:2]
            if new_lang in SUPPORTED_LANGS and pref.language != new_lang:
                pref.language = new_lang
                changed = True

        if 'categories' in data and isinstance(data['categories'], dict):
            existing = pref.get_categories() or {}
            existing.update({k: bool(v) for k, v in data['categories'].items()})
            pref.set_categories(existing)
            changed = True

        if changed:
            db.session.add(pref)
            db.session.commit()

        return jsonify({
            'success': True,
            'preferences': pref.to_dict(),
        })
    except Exception as e:
        try:
            from app import db as _db
            _db.session.rollback()
        except Exception:
            pass
        current_app.logger.error(f"update preferences failed: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan mete ajou paramèt yo.'}), 500


# ═══════════════════════════════════════════════════════════════════════
# WEB PUSH SUBSCRIPTION ENDPOINTS (PWA / browser install flow)
# ═══════════════════════════════════════════════════════════════════════

@main_bp.route('/api/push/public-key')
def api_push_public_key():
    """Expose the VAPID applicationServerKey for the service worker.

    Returns base64 (URL-safe, unpadded) so the browser can call
    `registration.pushManager.subscribe({ applicationServerKey })`.
    """
    try:
        from app.services.push_service import PushService
        import base64
        raw = PushService.public_key() or ''
        if raw and not raw.startswith('-----'):
            try:
                decoded = base64.b64decode(raw + '=' * (-len(raw) % 4), validate=False)
                encoded = base64.urlsafe_b64encode(decoded).decode().rstrip('=')
                return jsonify({'success': True, 'public_key': encoded})
            except Exception:
                pass
        return jsonify({
            'success': bool(raw),
            'public_key': raw,
            'configured': PushService.is_configured(),
        })
    except Exception as e:
        current_app.logger.error(f"push public_key failed: {e}")
        return jsonify({'success': False, 'public_key': '', 'configured': False}), 500


@main_bp.route('/api/push/subscribe', methods=['POST'])
@login_required
def api_push_subscribe():
    """Store a new PushSubscription (or reactivate an existing endpoint).

    Body (JSON):
        endpoint   — push service endpoint
        keys       — { p256dh, auth }
        device_type, browser, os — optional metadata
    """
    try:
        from app import db
        from app.models.notification import PushSubscription

        data = request.get_json(silent=True) or {}
        endpoint = (data.get('endpoint') or '').strip()
        keys = data.get('keys') or {}
        if not endpoint or not keys.get('p256dh') or not keys.get('auth'):
            return jsonify({
                'success': False,
                'message': 'Paramèt abònman Web Push ki manke.',
            }), 400

        existing = PushSubscription.query.filter_by(endpoint=endpoint).first()
        if existing:
            existing.user_id = current_user.id
            existing.p256dh = str(keys['p256dh'])
            existing.auth = str(keys['auth'])
            existing.is_active = True
            existing.fail_count = 0
            for field in ('device_type', 'browser', 'os'):
                if data.get(field):
                    setattr(existing, field, str(data[field])[:40])
            db.session.add(existing)
            db.session.commit()
            return jsonify({
                'success': True,
                'subscription_id': existing.id,
                'reactivated': True,
            })

        ua = (request.headers.get('User-Agent') or '')[:400] or None
        sub = PushSubscription(
            user_id=current_user.id,
            endpoint=endpoint,
            p256dh=str(keys['p256dh']),
            auth=str(keys['auth']),
            device_type=(str(data.get('device_type'))[:30] if data.get('device_type') else None),
            browser=(str(data.get('browser'))[:40] if data.get('browser') else None),
            os=(str(data.get('os'))[:40] if data.get('os') else None),
            user_agent=ua,
            is_active=True,
            fail_count=0,
        )
        db.session.add(sub)
        db.session.commit()
        return jsonify({
            'success': True,
            'subscription_id': sub.id,
            'reactivated': False,
        })
    except Exception as e:
        try:
            from app import db as _db
            _db.session.rollback()
        except Exception:
            pass
        current_app.logger.error(f"push subscribe failed: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan abònman Web Push la.'}), 500


@main_bp.route('/api/push/unsubscribe', methods=['POST'])
@login_required
def api_push_unsubscribe():
    """Deactivate a push subscription (called by the service worker on user opt-out)."""
    try:
        from app import db
        from app.models.notification import PushSubscription

        data = request.get_json(silent=True) or {}
        endpoint = (data.get('endpoint') or '').strip()
        sub_id = data.get('subscription_id')

        sub = None
        if sub_id:
            try:
                sub = PushSubscription.query.filter_by(
                    id=int(sub_id), user_id=current_user.id
                ).first()
            except (ValueError, TypeError):
                sub = None
        if not sub and endpoint:
            sub = PushSubscription.query.filter_by(
                endpoint=endpoint, user_id=current_user.id
            ).first()

        if not sub:
            return jsonify({'success': True, 'removed': False})

        sub.deactivate('user opt-out')
        db.session.add(sub)
        db.session.commit()
        return jsonify({'success': True, 'removed': True})
    except Exception as e:
        try:
            from app import db as _db
            _db.session.rollback()
        except Exception:
            pass
        current_app.logger.error(f"push unsubscribe failed: {e}")
        return jsonify({'success': False, 'message': 'Erè pandan dezabònman Web Push la.'}), 500


@main_bp.route('/api/push/devices')
@login_required
def api_push_devices():
    """List the user's active push devices (for the preferences UI)."""
    try:
        from app.models.notification import PushSubscription
        subs = PushSubscription.query.filter_by(
            user_id=current_user.id
        ).order_by(PushSubscription.created_at.desc()).all()
        return jsonify({
            'success': True,
            'devices': [s.to_dict() for s in subs],
        })
    except Exception as e:
        current_app.logger.error(f"push devices failed: {e}")
        return jsonify({'success': False, 'devices': []}), 500
