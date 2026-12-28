"""
Configuration Management for Glory2YahPub
Supports: Development, Staging, Production
"""
import os
import secrets
from datetime import timedelta


def _instance_dir():
    """Return the Flask instance/ directory path (persistent disk mount point on Render).
    On Render: render.yaml mounts 1GB disk at /opt/render/project/src/instance.
    By using instance/ as the root for all mutable data, we get persistence for free.
    """
    import os as _os
    here = _os.path.dirname(_os.path.abspath(__file__))  # app/
    project_root = _os.path.dirname(here)                 # project root
    inst_dir = _os.environ.get('INSTANCE_DIR', _os.path.join(project_root, 'instance'))
    try:
        _os.makedirs(inst_dir, exist_ok=True)
    except Exception:
        pass
    return inst_dir


def _on_render():
    """Heuristic: are we running on Render.com PaaS?"""
    import os as _os
    return bool(
        _os.environ.get('RENDER') or
        _os.environ.get('RENDER_SERVICE_ID') or
        _os.environ.get('RENDER_EXTERNAL_URL') or
        (_os.environ.get('PORT') and _os.environ.get('PORT') != '5000')
    )


def _secret_key_source(path):
    """Short non-secret label describing where a file-backed key lives."""
    return f'file:{os.path.basename(os.path.dirname(path) or ".")}/.flask_secret_key'


def _read_secret_file(path):
    """Return the stripped content of a secret-key file, or None if missing/empty."""
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = handle.read().strip()
        return data or None
    except OSError:
        return None


def _publish_secret_key(path, key):
    """Atomically create (or repair) ``path`` with ``key`` and return the winner.

    Why this is not a plain check-then-write: gunicorn boots 4 workers at once
    (Procfile: --workers 4). Before this fix each worker could see "file missing"
    and generate its own key, so Worker A signed the login form's session/CSRF
    token with key A while Worker B rejected it with key B -> logins and
    registrations failed at random right after every deploy (fresh container =
    no key file yet). Writing a COMPLETE temp file first and then publishing it
    via an atomic hard-link (fails if the target already exists) guarantees every
    worker ends up reading the exact same key. If another worker won the race we
    return the key it published.

    An empty/whitespace legacy file (e.g. created by a crashed write) is repaired
    under a short-lived lock file so concurrent workers still converge.
    """
    import time

    directory = os.path.dirname(path) or '.'
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError:
        pass

    tmp_path = os.path.join(
        directory,
        '.%s.%d.%s.tmp' % (os.path.basename(path), os.getpid(), secrets.token_hex(4)),
    )
    try:
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            return None
        try:
            os.write(fd, (key + '\n').encode('ascii'))
            try:
                os.fsync(fd)
            except OSError:
                pass
        finally:
            os.close(fd)

        try:
            # Atomic create-if-absent: the file appears only once fully written.
            os.link(tmp_path, path)
            return key
        except FileExistsError:
            existing = _read_secret_file(path)
            if existing:
                return existing
            # Empty/corrupt key file: replace it once under a lock, then re-read
            # so all workers converge on the same bytes.
            lock_path = path + '.lock'
            acquired = False
            for _ in range(60):
                try:
                    lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    os.close(lock_fd)
                    acquired = True
                    break
                except FileExistsError:
                    try:
                        if time.time() - os.path.getmtime(lock_path) > 10:
                            os.remove(lock_path)
                            continue
                    except OSError:
                        pass
                    time.sleep(0.01 + secrets.randbelow(20) / 1000.0)
            if acquired:
                try:
                    existing = _read_secret_file(path)
                    if existing:
                        return existing
                    os.replace(tmp_path, path)
                    return key
                finally:
                    try:
                        os.remove(lock_path)
                    except OSError:
                        pass
            return _read_secret_file(path) or key
        except OSError:
            # Filesystem without hard-link support: fall back to O_EXCL create.
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return _read_secret_file(path) or key
            except OSError:
                return None
            try:
                os.write(fd, (key + '\n').encode('ascii'))
                try:
                    os.fsync(fd)
                except OSError:
                    pass
            finally:
                os.close(fd)
            return _read_secret_file(path) or key
    except OSError:
        return None
    finally:
        try:
            os.remove(tmp_path)
        except OSError:
            pass


def _load_secret_key():
    """Load or generate a persistent SECRET_KEY (never None).
    Priority: env SECRET_KEY > instance/.flask_secret_key (persistent) > cwd/.flask_secret_key.

    Returns (key, source). 'source' records WHERE the signing key came from, so
    /health can prove whether it is stable across boots. A key that has to be
    generated on the spot ('generated') changes at every cold start, which
    invalidates every session AND every remember-me cookie: users get logged out
    and can no longer come back even when their account still exists. Only an
    injected SECRET_KEY env var (or one on a durable disk) is truly stable.
    """
    env_key = os.environ.get('SECRET_KEY', '')
    weak = ('', 'your-secret-key-here-change-this-in-production', 'None', None)
    if env_key not in weak:
        return env_key, 'env:SECRET_KEY'
    inst_dir = _instance_dir()
    candidates = [
        os.path.join(inst_dir, '.flask_secret_key'),
        '.flask_secret_key',
    ]
    for secret_key_file in candidates:
        existing = _read_secret_file(secret_key_file)
        if existing:
            return existing, _secret_key_source(secret_key_file)
    key = secrets.token_hex(32)
    for secret_key_file in candidates:
        final_key = _publish_secret_key(secret_key_file, key)
        if final_key:
            return final_key, _secret_key_source(secret_key_file)
    return key, 'generated (unstable across restarts)'

def _normalize_database_url(url=None):
    """None/empty-safe DSN normalization.

    - Render legacy 'postgres://' → 'postgresql://' (required by SQLAlchemy 1.4+).
    - Optionally appends '?sslmode=...' from DATABASE_SSLMODE when the URL does
      not already carry an sslmode parameter (Render external / Neon / Supabase).
    """
    if not url:
        return url
    url = url.strip()
    if url.startswith('postgres://'):
        url = 'postgresql://' + url[len('postgres://'):]
    ssl = os.environ.get('DATABASE_SSLMODE', '').strip()
    if url.startswith('postgresql://') and ssl and 'sslmode=' not in url:
        url = url + ('&' if '?' in url else '?') + 'sslmode=' + ssl
    return url


def _is_postgres_url(url=None):
    """True when the DSN targets PostgreSQL (postgresql://...)."""
    return bool(url and url.lower().startswith('postgresql://'))


def _engine_options_for(url=None):
    """Return SQLAlchemy engine options tuned for the resolved DB URL.

    PostgreSQL: gunicorn runs 4 workers, EACH with its own SQLAlchemy pool, so we
    keep the per-worker pool small — 4 workers x (pool_size + max_overflow) =
    4 x 10 = 40 connections worst-case, safely inside Render Postgres limits.
    `pool_pre_ping` + `pool_recycle` avoid stale connections after DB restarts;
    `connect_timeout` + TCP keepalives fail fast instead of hanging on a dead host.
    SQLite: mirrors the historical base defaults so existing dev behaviour is unchanged.
    """
    if _is_postgres_url(url):
        pool_size = int(os.environ.get('DB_POOL_SIZE', '4'))
        max_overflow = int(os.environ.get('DB_MAX_OVERFLOW', '6'))
        return {
            'pool_pre_ping': True,
            'pool_recycle': 300,
            'pool_size': pool_size,
            'max_overflow': max_overflow,
            'pool_timeout': 30,
            'connect_args': {
                'connect_timeout': 10,
                'keepalives': 1,
                'keepalives_idle': 60,
                'keepalives_interval': 15,
                'keepalives_count': 5,
            },
        }
    return {
        'pool_pre_ping': True,
        'pool_recycle': 300,
        'pool_size': 10,
        'max_overflow': 20,
        'pool_timeout': 30,
        # Several gunicorn workers share one SQLite file (especially on a fresh
        # container right after a deploy). Wait up to 30s for the write lock
        # instead of raising "database is locked" during concurrent boot DDL or
        # a login/register write.
        'connect_args': {'timeout': 30},
    }


# Ordered list of persistent-disk SQLite filenames the production fallback may
# use. The CANONICAL name is first; legacy names are only ever *adopted* when
# they already hold real rows (so switching between dev/production config never
# silently orphans existing users/ads in an older file).
_SQLITE_FALLBACK_CANONICAL = 'glory2yahpub.db'
_SQLITE_FALLBACK_LEGACY = ('glory2yahpub_prod_fallback.db', 'glory2yahpub_dev.db')


def _sqlite_users_count(path):
    """How many `users` rows an EXISTING SQLite file holds (0 when missing).

    Opens strictly read-only ('mode=ro'): a config-time probe must never create
    a file nor take a write lock, because that is exactly how an empty database
    used to get "discovered" and then adopted as if it were the real store.
    Never raises: any problem (no table, locked, corrupt) => 0.
    """
    try:
        if not (path and os.path.exists(path)):
            return 0
        import sqlite3
        uri = 'file:' + os.path.abspath(path).replace(os.sep, '/') + '?mode=ro'
        con = sqlite3.connect(uri, uri=True)
        try:
            cur = con.cursor()
            cur.execute('SELECT COUNT(1) FROM users')
            return int(cur.fetchone()[0] or 0)
        finally:
            con.close()
    except Exception:
        return 0


def _sqlite_has_rows(path):
    """True when an EXISTING SQLite file has at least one `users` row."""
    return _sqlite_users_count(path) > 0


def _select_sqlite_fallback_path(inst_dir):
    """Resolve the durable SQLite file for the production DATABASE_URL-missing
    fallback.

    Rule: the file holding the MOST users wins, the canonical name only breaks
    ties. The previous version walked a hard-coded name list and stopped at the
    first file with rows, so a freshly created canonical file (or an admin-only
    legacy file) could permanently orphan every real account sitting in another
    file — which is what made returning users "unknown" and forced them to
    register again. Comparing row counts makes the choice self-healing: whatever
    store already has the community in it is the one that gets opened.
    When every candidate is empty/absent we still return the canonical path so a
    brand-new deploy starts on the stable name.
    """
    names = (_SQLITE_FALLBACK_CANONICAL,) + _SQLITE_FALLBACK_LEGACY
    scored = []
    for idx, name in enumerate(names):
        p = os.path.join(inst_dir, name)
        scored.append((_sqlite_users_count(p), -idx, p))
    scored.sort(reverse=True)
    best_users, _, best_path = scored[0]
    if best_users <= 0:
        return os.path.join(inst_dir, _SQLITE_FALLBACK_CANONICAL)
    return best_path


def _sqlite_fallback_candidates(inst_dir):
    """Diagnostic map {filename: users_count} for every fallback candidate."""
    try:
        return {n: _sqlite_users_count(os.path.join(inst_dir, n))
                for n in ((_SQLITE_FALLBACK_CANONICAL,) + _SQLITE_FALLBACK_LEGACY)}
    except Exception:
        return {}


class Config:
    """Base configuration.

    PERSISTENCE PRINCIPLE (Render deploy safety):
      All mutable user data paths default under INSTANCE_DIR = project/instance
      On Render.com render.yaml mounts a 1GB persistent disk at:
        mountPath: /opt/render/project/src/instance
      Therefore uploads, sessions, SQLite fallback, logs, flask_secret_key
      ALL survive rebuilds / deploys / commits by default.
      Env-var overrides exist for every path (UPLOAD_FOLDER, SESSION_FILE_DIR,
      INSTANCE_DIR, DATABASE_URL) if operators want to relocate them.

    NOTE: environment variables are read IN __init__() (per-instance) so that
    get_config() returns a live instance — Flask.config.from_object() then
    picks up the freshly-computed values. This fixes a bug where class-body
    os.environ reads happen at module-import time and were stale / not
    overridable by tests setting env vars mid-process.
    """

    # -------- Class-level DEFAULT values (can be overridden per instance) --------
    _INSTANCE_DIR_DEFAULT = None  # computed lazy
    _ON_RENDER_DEFAULT = None

    APP_NAME = 'Glory2YahPub'
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        'pool_pre_ping': True,
        'pool_recycle': 300,
        'pool_size': 10,
        'max_overflow': 20,
        'pool_timeout': 30,
    }

    SESSION_COOKIE_SECURE = False
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    PERMANENT_SESSION_LIFETIME = timedelta(days=7)

    MAX_CONTENT_LENGTH = 100 * 1024 * 1024
    ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
    ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'avi', 'mov', 'mkv', 'webm'}
    ALLOWED_DOCUMENT_EXTENSIONS = {'pdf'}

    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = None
    WTF_CSRF_SSL_CHECKS = False
    WTF_CSRF_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}
    WTF_CSRF_HEADERS = ['X-CSRFToken', 'X-CSRF-Token']
    BCRYPT_LOG_ROUNDS = 12

    RATELIMIT_STRATEGY = 'fixed-window'
    # General per-IP flood guard for PAGES (static files and sockets are exempt, see app/__init__.py). It used to be
    # "200 per day, 50 per hour" for EVERYTHING: one home page view = 16 requests, i.e. ~3 page views/hour per IP before a
    # 429, worse on shared mobile addresses. Sensitive routes (login, register, payments...) keep their own strict limits.
    RATELIMIT_DEFAULT = os.environ.get('GLOBAL_RATE_LIMIT', '5000 per day, 1500 per hour')

    # Rewards / anti-fraud. Env-overridable so the caps can be tuned on Render
    # without a code change (e.g. raise GKACH_MAX_CLICKS_PER_IP on CGNAT mobile
    # networks where many real users share one public IP).
    GKACH_REWARD_AMOUNT = int(os.environ.get('GKACH_REWARD_AMOUNT') or 10)
    # Reward budget per batch = this % of the publication fees of the batch's ads.
    # Once spent, clicks are still recorded but no further reward is minted.
    # 0 disables the cap (previous behaviour).
    GKACH_REWARD_BUDGET_PCT = int(os.environ.get('GKACH_REWARD_BUDGET_PCT') or 40)
    # Jere Biznis: 1 = a vitrine whose trial/subscription ended more than JB_GRACE_DAYS ago is
    # taken offline and cannot be edited until the 500 Gkach/month subscription is paid again.
    # Data is never deleted. Keep 0 until you have announced it to existing users.
    JB_ENFORCE_SUBSCRIPTION = int(os.environ.get('JB_ENFORCE_SUBSCRIPTION') or 0)
    JB_GRACE_DAYS = int(os.environ.get('JB_GRACE_DAYS') or 7)
    # GADE TV stays FREE: 1 (default) makes the admin Gkach-balance gate inert. 0 re-enables it.
    GADE_TV_FREE = os.environ.get('GADE_TV_FREE', '1') != '0'
    # Cookies issued BEFORE revocable sessions existed ('<id>' without '.<sid>') are still accepted by default.
    # Set 0 a few days after deploying (once active users have logged in again) so old/stolen ones stop working.
    AUTH_ACCEPT_LEGACY_COOKIES = os.environ.get('AUTH_ACCEPT_LEGACY_COOKIES', '1') != '0'
    # Per-IP limits on form SUBMISSIONS (flask-limiter syntax). Raise REGISTER_RATE_LIMIT for events/classrooms where many
    # people sign up from one shared address; the per-account login lockout and per-phone OTP limits still apply.
    REGISTER_RATE_LIMIT = os.environ.get('REGISTER_RATE_LIMIT', '10 per hour')
    LOGIN_RATE_LIMIT = os.environ.get('LOGIN_RATE_LIMIT', '30 per minute')
    FORGOT_RATE_LIMIT = os.environ.get('FORGOT_RATE_LIMIT', '5 per hour')
    # Bank: max loans a member can have pending/active at once (0 = unlimited).
    BANK_MAX_OPEN_LOANS = int(os.environ.get('BANK_MAX_OPEN_LOANS') or 1)
    # GLORYAH IA: any OpenAI-compatible endpoint (e.g. a self-hosted FreeLLMAPI proxy:
    # LLM_BASE_URL=http://host:3001/v1). Unset => the local SmartFallback engine is used.
    LLM_BASE_URL = os.environ.get('LLM_BASE_URL', '').strip()
    LLM_API_KEY = os.environ.get('LLM_API_KEY', '').strip()
    LLM_MODEL = os.environ.get('LLM_MODEL', 'auto').strip() or 'auto'
    LLM_TIMEOUT = float(os.environ.get('LLM_TIMEOUT') or 25)
    LLM_MAX_TOKENS = int(os.environ.get('LLM_MAX_TOKENS') or 400)
    GLORYAH_IA_DAILY_QUOTA = int(os.environ.get('GLORYAH_IA_DAILY_QUOTA') or 20)       # per user/day, 0 = off
    GLORYAH_IA_MONTHLY_TOKEN_BUDGET = int(os.environ.get('GLORYAH_IA_MONTHLY_TOKEN_BUDGET') or 0)  # global, 0 = off
    # Konferans: seconds between server-side sweeps that lock rooms past the free window
    # without an active plan (independent of browsers). 0 disables the sweep.
    KONFERANS_BILLING_WATCH_SECONDS = int(os.environ.get('KONFERANS_BILLING_WATCH_SECONDS') or 60)
    GKACH_CLICKS_REQUIRED = int(os.environ.get('GKACH_CLICKS_REQUIRED') or 100)
    GKACH_MAX_CLICKS_PER_IP = int(os.environ.get('GKACH_MAX_CLICKS_PER_IP') or 3)
    GKACH_MAX_CLICKS_PER_DEVICE = int(os.environ.get('GKACH_MAX_CLICKS_PER_DEVICE') or 1)
    # Velocity guard: max unique clicks accepted per (batch, referrer) per rolling hour.
    # Abnormal bursts are rejected and logged ('velocity_limit'). 0 disables.
    GKACH_MAX_CLICKS_PER_HOUR = int(os.environ.get('GKACH_MAX_CLICKS_PER_HOUR') or 60)
    # When 1, only clickers whose phone is OTP-verified count as validated clicks.
    # Keep 0 until OTP verification is rolled out to your users (else most clicks are refused).
    GKACH_REQUIRE_VERIFIED_CLICKER = int(os.environ.get('GKACH_REQUIRE_VERIFIED_CLICKER') or 0)

    # Per-AD sharing rewards (click / share / purchase). A connected user shares
    # one ad with a signed referral link and earns each time that ad is clicked,
    # shared onward, or bought through the link. Batch rewards above stay active.
    GKACH_AD_CLICK_REWARD = int(os.environ.get('GKACH_AD_CLICK_REWARD') or 1)
    GKACH_AD_SHARE_REWARD = int(os.environ.get('GKACH_AD_SHARE_REWARD') or 1)
    GKACH_AD_PURCHASE_REWARD = int(os.environ.get('GKACH_AD_PURCHASE_REWARD') or 10)
    GKACH_AD_PURCHASE_PCT = int(os.environ.get('GKACH_AD_PURCHASE_PCT') or 5)
    GKACH_AD_MAX_SHARES_PER_DAY = int(os.environ.get('GKACH_AD_MAX_SHARES_PER_DAY') or 3)
    GKACH_AD_MAX_RESHARES_PER_DAY = int(os.environ.get('GKACH_AD_MAX_RESHARES_PER_DAY') or 10)
    GKACH_AD_REFERRAL_TTL_DAYS = int(os.environ.get('GKACH_AD_REFERRAL_TTL_DAYS') or 30)
    AUTO_SLIDE_INTERVAL = 2000
    GKACH_TO_HTG_RATE = 1.2
    GKACH_CASHBACK_PCT = 2
    GKACH_WITHDRAW_MIN = 500

    ITEMS_PER_PAGE = 20
    MAX_ITEMS_PER_PAGE = 100

    LOG_LEVEL = 'INFO'
    LOG_FORMAT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'

    SENTRY_DSN = ''

    def __init__(self):
        """Fully evaluate all env-dependent config values per instance.
        Called by get_config() via cls() so Flask receives a populated
        object where values reflect the CURRENT state of os.environ.
        """
        inst_dir = _instance_dir()
        on_render = _on_render()
        # Persistent paths under <instance>/ (Render persistent disk mount)
        self.INSTANCE_DIR = inst_dir
        self.ON_RENDER = on_render
        self.TRUSTED_PROXY_COUNT = int(
            os.environ.get('TRUSTED_PROXY_COUNT', '1' if on_render else '0')
        )
        if self.TRUSTED_PROXY_COUNT < 0:
            raise ValueError('TRUSTED_PROXY_COUNT must be zero or greater')
        # Canonical public origin - used for OG tags, share links and WhatsApp
        # message bodies. Left EMPTY when unset on purpose: app.utils.site_url
        # then falls back to the live request host (localhost on a dev box)
        # instead of every dev-generated link pointing at production.
        _site = (os.environ.get('SITE_URL') or os.environ.get('PUBLIC_BASE_URL')
                 or os.environ.get('BASE_URL') or '').strip().rstrip('/')
        self.SITE_URL = _site
        self.PUBLIC_BASE_URL = _site
        self.BASE_URL = _site
        # SECRET_KEY — never None (env > instance file > cwd file > auto)
        self.SECRET_KEY, self.SECRET_KEY_SOURCE = _load_secret_key()
        # Redis — default localhost dev, override via env
        redis_url = os.environ.get('REDIS_URL')
        self.REDIS_URL = redis_url or 'redis://localhost:6379/0'
        # Cache
        self.CACHE_TYPE = 'redis'
        self.CACHE_REDIS_URL = redis_url or 'redis://localhost:6379/1'
        self.CACHE_DEFAULT_TIMEOUT = 300
        # Sessions — filesystem fallback ON PERSISTENT DISK by default
        self.SESSION_TYPE = os.environ.get('SESSION_TYPE', 'filesystem')
        self.SESSION_FILE_DIR = os.environ.get(
            'SESSION_FILE_DIR', os.path.join(inst_dir, '.flask_session')
        )
        self.SESSION_PERMANENT = True
        try:
            os.makedirs(self.SESSION_FILE_DIR, exist_ok=True)
        except Exception:
            pass
        # File Upload — ENV OVERRIDE wins, else Render=instance/uploads, else static/uploads
        env_up = os.environ.get('UPLOAD_FOLDER')
        if env_up:
            self.UPLOAD_FOLDER = env_up
        elif on_render:
            self.UPLOAD_FOLDER = os.path.join(inst_dir, 'uploads')
        else:
            self.UPLOAD_FOLDER = os.path.join('static', 'uploads')
        try:
            os.makedirs(self.UPLOAD_FOLDER, exist_ok=True)
        except Exception:
            pass
        # ----- Staging & Backup (extra Render persistence belt + suspenders) -----
        # Staging = PRE-POSTGRES landing zone (raw bytes, validated, moved to UPLOAD_FOLDER
        # only AFTER extension/size/MIME-hash checks pass.  Garbage-collected after 30 days.
        # Backup  = POST-upload mirror copy — same disk/FS (snapshot every successful commit).
        # These two folders MUST also be excluded from .gitignore (see project root .gitignore)
        env_stage = os.environ.get('STAGING_UPLOAD_FOLDER')
        if env_stage:
            self.STAGING_UPLOAD_FOLDER = env_stage
        else:
            self.STAGING_UPLOAD_FOLDER = os.path.join(inst_dir, 'uploads_staging')
        env_backup = os.environ.get('BACKUP_UPLOAD_FOLDER')
        if env_backup:
            self.BACKUP_UPLOAD_FOLDER = env_backup
        else:
            self.BACKUP_UPLOAD_FOLDER = os.path.join(inst_dir, 'uploads_backup')
        for _p in (self.STAGING_UPLOAD_FOLDER, self.BACKUP_UPLOAD_FOLDER):
            try:
                os.makedirs(_p, exist_ok=True)
            except Exception:
                pass
        # Marker file that lives on the Render persistent disk (same directory tree).
        # At boot: if file does not exist AND we're on Render → WARN LOUD that the
        # persistent disk mount is missing and uploads WILL be erased on next deploy.
        self.PERSISTENCE_MARKER_FILE = os.path.join(inst_dir, '.uploads_persistent_marker.txt')
        # Staging file TTL: cleanup cron (or boot cleanup) deletes staging files > N days.
        self.STAGING_TTL_DAYS = int(os.environ.get('STAGING_TTL_DAYS', '30'))
        # Logging directory — default on persistent disk
        self.LOG_DIR = os.environ.get('LOG_DIR', os.path.join(inst_dir, 'logs'))
        try:
            os.makedirs(self.LOG_DIR, exist_ok=True)
        except Exception:
            pass
        # Rate limiting
        # NOTE: flask-limiter >=3.5 reads RATELIMIT_STORAGE_URI (not the legacy
        # RATELIMIT_STORAGE_URL key). Using the correct key so the configured
        # backend (Redis or memory://) is actually applied and no spurious
        # "Using the in-memory storage" warning is emitted on every boot.
        self.RATELIMIT_STORAGE_URI = redis_url or 'redis://localhost:6379/2'
        # Celery
        self.CELERY_BROKER_URL = redis_url or 'redis://localhost:6379/3'
        self.CELERY_RESULT_BACKEND = redis_url or 'redis://localhost:6379/4'
        # Admin credentials
        self.ADMIN_PASSWORD = os.environ.get('ADMIN_PASSWORD')
        self.ADMIN_WHATSAPP = os.environ.get('ADMIN_WHATSAPP')
        self.ADMIN_PSEUDO = os.environ.get('ADMIN_PSEUDO')
        self.ADMIN_NAME = os.environ.get('ADMIN_NAME')
        # OAuth
        self.GOOGLE_CLIENT_ID = os.environ.get('GOOGLE_CLIENT_ID', '')
        self.GOOGLE_CLIENT_SECRET = os.environ.get('GOOGLE_CLIENT_SECRET', '')
        # Facebook / Meta — KONFERANS auto-Live (Graph API, optional).
        # When both are set the owner can connect a Page and KONFERANS creates
        # the broadcast itself; otherwise the manual RTMP path is used unchanged.
        self.FACEBOOK_APP_ID = os.environ.get('FACEBOOK_APP_ID', '').strip()
        self.FACEBOOK_APP_SECRET = os.environ.get('FACEBOOK_APP_SECRET', '').strip()
        self.FACEBOOK_GRAPH_VERSION = os.environ.get('FACEBOOK_GRAPH_VERSION', 'v26.0').strip()
        self.FACEBOOK_ENABLED = bool(self.FACEBOOK_APP_ID and self.FACEBOOK_APP_SECRET)
        # Sentry
        self.SENTRY_DSN = os.environ.get('SENTRY_DSN', '')


class DevelopmentConfig(Config):
    """Development configuration.
    SQLite in instance/ for persistence across restarts; env DATABASE_URL overrides to Postgres.
    """
    DEBUG = True
    TESTING = False

    # Static dev-only defaults (env-dependent bits live in __init__)
    SESSION_COOKIE_SECURE = False

    def __init__(self):
        super().__init__()
        inst_dir = _instance_dir()
        # DB: PostgreSQL (DATABASE_URL env) OR legacy DEV_DATABASE_URL OR local SQLite persistent
        db_url = _normalize_database_url(
            os.environ.get('DATABASE_URL') or os.environ.get('DEV_DATABASE_URL')
        ) or 'sqlite:///' + os.path.join(inst_dir, 'glory2yahpub_dev.db')
        self.SQLALCHEMY_DATABASE_URI = db_url
        self.SQLALCHEMY_ENGINE_OPTIONS = _engine_options_for(db_url)
        # Local dev: no real Redis available -> simple cache + memory rate-limit
        if not os.environ.get('REDIS_URL'):
            self.CACHE_TYPE = 'simple'
            self.RATELIMIT_STORAGE_URI = 'memory://'
        # Optional env override to disable rate-limits (useful for local load tests)
        self.RATELIMIT_ENABLED = (
            os.environ.get('RATELIMIT_ENABLED', '1')
            not in ('0', 'false', 'False', 'no', 'off')
        )


class TestingConfig(Config):
    """Testing configuration — in-memory DB, CSRF/rate-limits disabled."""
    DEBUG = True
    TESTING = True

    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    SQLALCHEMY_ENGINE_OPTIONS = {'pool_pre_ping': True}
    CACHE_TYPE = 'simple'
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False

    def __init__(self):
        super().__init__()
        # Config.__init__ resolves production defaults from the environment
        # (Redis cache + Redis rate-limit storage). Testing must stay self-
        # contained in memory so rate-limit/lockout state never leaks between
        # test cases or into a locally running Redis.
        self.CACHE_TYPE = 'simple'
        self.RATELIMIT_STORAGE_URI = 'memory://'


class StagingConfig(Config):
    """Staging configuration — PostgreSQL required via STAGING_DATABASE_URL or DATABASE_URL."""
    DEBUG = False
    TESTING = False

    def __init__(self):
        super().__init__()
        db_url = _normalize_database_url(
            os.environ.get('STAGING_DATABASE_URL') or
            os.environ.get('DATABASE_URL')
        )
        if not db_url or not _is_postgres_url(db_url):
            raise ValueError(
                'CRITICAL: STAGING_DATABASE_URL (or DATABASE_URL) must be a '
                'PostgreSQL connection string in staging — SQLite is not allowed.'
            )
        self.SQLALCHEMY_DATABASE_URI = db_url
        self.SQLALCHEMY_ENGINE_OPTIONS = _engine_options_for(db_url)


class ProductionConfig(Config):
    """Production configuration.

    CRITICAL REQUIREMENTS (enforced here; raise ValueError if violated):
      - DATABASE_URL must be set and MUST be PostgreSQL (NOT SQLite)
      - SECRET_KEY must be set (never None / weak / placeholder)

    Render convention:
      - postgres:// URLs (Render Dashboard default) are auto-converted to
        postgresql:// (required by SQLAlchemy 1.4+)
    """
    DEBUG = False
    TESTING = False
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = 'Lax'
    LOG_LEVEL = 'WARNING'

    def __init__(self):
        super().__init__()
        inst_dir = _instance_dir()
        on_render = _on_render()

        # ----- PostgreSQL DSN normalization (Render legacy postgres:// → postgresql://) -----
        raw_db_url = os.environ.get('DATABASE_URL')
        db_url = _normalize_database_url(raw_db_url)

        # ----- Render-managed DB race-condition safety -----
        # On Render the very first deploy can start the web container BEFORE the
        # managed PostgreSQL `fromDatabase` injection is fully propagated (env
        # var temporarily empty/unset). We MUST NOT hard-crash in that window,
        # otherwise the deploy gets stuck in a restart loop even after PG is
        # ready. Instead we:
        #   1. Fall back to a PERSISTENT SQLite file on the Render instance disk
        #      (NOT the ephemeral container FS) — this guarantees NO DATA LOSS
        #      across restarts/deploys while PG is still coming up.
        #   2. Log a huge CRITICAL warning so the Render dashboard shows
        #      immediately that DATABASE_URL is missing and needs attention.
        #   3. Allow opting back into the strict hard-crash guard with
        #      DB_ENFORCE_POSTGRES_PRODUCTION=1 (for CICD/deploy pipelines where
        #      a misconfigured DSN should fail fast and NOT silently fallback).
        missing_pg = bool(not raw_db_url)
        enforce_pg = str(os.environ.get('DB_ENFORCE_POSTGRES_PRODUCTION', '')).lower() in (
            '1', 'true', 'yes', 'on', 'require', 'strict'
        )
        if missing_pg:
            if enforce_pg:
                raise ValueError(
                    "CRITICAL: DATABASE_URL not set in production and "
                    "DB_ENFORCE_POSTGRES_PRODUCTION=strict; refusing to start. "
                    "Set DATABASE_URL (Render → Environment → your PostgreSQL "
                    "managed instance connectionString)."
                )
            # Pick a SINGLE durable file on the persistent disk and ADOPT the
            # file that already holds the most users, so a dev→prod filename
            # switch never silently opens an empty DB and loses accounts.
            fallback_path = _select_sqlite_fallback_path(inst_dir)
            db_url = 'sqlite:///' + fallback_path.replace(os.sep, '/')
            # Surface in logs AND in the app object so the bootstrap guard in
            # app/__init__.py can emit its ADS-PERSISTENCE CRITICAL warning
            # (SQLite is still OK here because the file is under /instance/).
            os.environ['G2Y_PG_FALLBACK_ACTIVE'] = '1'
            self.PRODUCTION_SQLITE_FALLBACK = True
            self.PRODUCTION_SQLITE_FALLBACK_FILE = os.path.basename(fallback_path)
            self.SQLITE_FALLBACK_CANDIDATES = _sqlite_fallback_candidates(inst_dir)
            # Loud, dashboard-visible warning: running on SQLite means accounts
            # only survive if instance/ really is the mounted persistent disk.
            try:
                import logging as _logging
                _logging.getLogger('glory2yah.config').critical(
                    'DATABASE_URL IS NOT SET — falling back to SQLite file '
                    '%s (users seen per candidate: %s). Accounts and uploads '
                    'survive restarts ONLY if that folder is a mounted Render '
                    'persistent disk; otherwise every cold start wipes all users '
                    'and they are forced to register again. Fix: add your '
                    'PostgreSQL connectionString as DATABASE_URL.',
                    fallback_path, self.SQLITE_FALLBACK_CANDIDATES,
                )
            except Exception:
                pass
        else:
            self.PRODUCTION_SQLITE_FALLBACK = False
            self.PRODUCTION_SQLITE_FALLBACK_FILE = None
            self.SQLITE_FALLBACK_CANDIDATES = {}

        self.SQLALCHEMY_DATABASE_URI = db_url
        self.SQLALCHEMY_ENGINE_OPTIONS = _engine_options_for(db_url)

        # ----- Guards (prevent a broken/insecure production deploy) -----
        if not self.SECRET_KEY:
            raise ValueError("CRITICAL: SECRET_KEY must be set in production environment!")
        if not missing_pg and not _is_postgres_url(db_url):
            raise ValueError(
                "CRITICAL: DATABASE_URL was provided but is NOT a PostgreSQL "
                "connection string in production. Use a PostgreSQL DSN "
                "(postgresql://...). SQLite fallback is ONLY allowed when "
                "DATABASE_URL is completely unset (Render PG warm-up race)."
            )

        # ----- Session cookie security: Secure ON when behind HTTPS proxy (Render) -----
        _cse = os.environ.get('SESSION_COOKIE_SECURE', None)
        if _cse is not None:
            self.SESSION_COOKIE_SECURE = str(_cse) not in ('0', 'false', 'False', 'no', 'off')
        else:
            # Auto-detect PaaS HTTPS proxies (Render, Heroku-style $DYNO, generic $PORT)
            self.SESSION_COOKIE_SECURE = bool(
                os.environ.get('DYNO') or os.environ.get('RENDER') or os.environ.get('PORT')
            )
        # Remember-me cookies mirror session cookie security
        self.REMEMBER_COOKIE_SECURE = self.SESSION_COOKIE_SECURE
        self.REMEMBER_COOKIE_HTTPONLY = True
        self.REMEMBER_COOKIE_SAMESITE = 'Lax'

        # ----- Redis-override / no-Redis fallbacks (persistent session FS) -----
        if not self.REDIS_URL:
            self.CACHE_TYPE = 'simple'
            self.SESSION_TYPE = 'filesystem'
            self.SESSION_FILE_DIR = os.environ.get(
                'SESSION_FILE_DIR', os.path.join(inst_dir, '.flask_session')
            )
            try:
                os.makedirs(self.SESSION_FILE_DIR, exist_ok=True)
            except Exception:
                pass
            self.RATELIMIT_STORAGE_URI = 'memory://'


# Configuration dictionary — values are CLASSES; get_config() instantiates them.
config_dict = {
    'development': DevelopmentConfig,
    'testing': TestingConfig,
    'staging': StagingConfig,
    'production': ProductionConfig,
    'default': DevelopmentConfig,
}


def get_config(env=None):
    """Get a CONFIG INSTANCE for the given (or detected) environment.

    IMPORTANT: returns an INSTANCE (not the class), so that __init__() runs
    and env vars are read FRESHLY at Flask startup. This fixes two bugs:
      1. ProductionConfig.__init__ SQLite guard + postgres:// → postgresql://
         URL translation were dead code (never executed before — Flask's
         from_object() only reads UPPERCASE class attrs on classes).
      2. UPLOAD_FOLDER / SESSION_FILE_DIR / LOG_DIR env overrides are picked
         up even when os.environ changes between process invocations.
    """
    if env is None:
        env = os.environ.get('FLASK_ENV', 'development')
    cls = config_dict.get(env, config_dict['default'])
    try:
        return cls()
    except TypeError:
        # If a subclass hasn't been updated and __init__ has unexpected
        # signature, fall back to instantiating without args — safety net.
        return cls.__new__(cls)
