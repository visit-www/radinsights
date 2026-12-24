# Load environment variables (must be first!)
# Order: .env -> .env.local (local overrides) -> .env.production (when ENV=production)
# .env.local overrides shell/vercel vars so USE_LOCAL_DB works for local runs
import os
from pathlib import Path
from dotenv import load_dotenv
_env_dir = Path(__file__).resolve().parent
load_dotenv(_env_dir / '.env', override=True)  # .env overrides shell (avoids stale R2_* etc)
load_dotenv(_env_dir / '.env.local', override=True)  # Local overrides (e.g. USE_LOCAL_DB=1)
if os.getenv('ENV') == 'production' or os.getenv('FLASK_ENV') == 'production':
    load_dotenv(_env_dir / '.env.production', override=True)

# Configure logging (before any module imports that use logging)
import logging
from urllib.parse import quote_plus as _quote_plus

# Structured JSON logging for production; human-readable for local dev
_is_production = os.getenv('VERCEL_ENV') == 'production'
if _is_production:
    class _JSONFormatter(logging.Formatter):
        def format(self, record):
            import json as _j
            return _j.dumps({
                'ts': self.formatTime(record),
                'level': record.levelname,
                'logger': record.name,
                'msg': record.getMessage(),
            })
    _handler = logging.StreamHandler()
    _handler.setFormatter(_JSONFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[_handler])
else:
    logging.basicConfig(
        level=logging.INFO if not os.getenv('FLASK_DEBUG') else logging.DEBUG,
        format='%(asctime)s [%(name)s] %(levelname)s: %(message)s',
    )
logger = logging.getLogger(__name__)

# ==================== SENTRY ERROR TRACKING ====================
_sentry_dsn = os.getenv('SENTRY_DSN')
if _sentry_dsn:
    import sentry_sdk
    from sentry_sdk.integrations.flask import FlaskIntegration
    from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

    def _sentry_before_send(event, hint):
        """Scrub PII from Sentry events before sending."""
        if 'request' in event:
            req = event['request']
            # Remove cookies and authorization headers
            if 'headers' in req:
                req['headers'] = {
                    k: v for k, v in req['headers'].items()
                    if k.lower() not in ('cookie', 'authorization', 'x-csrf-token')
                }
            # Remove request body data (may contain user reports)
            req.pop('data', None)
        # Remove user IP address
        if 'user' in event:
            event['user'].pop('ip_address', None)
        return event

    sentry_sdk.init(
        dsn=_sentry_dsn,
        integrations=[FlaskIntegration(), SqlalchemyIntegration()],
        traces_sample_rate=float(os.getenv('SENTRY_TRACES_RATE', '0')),
        environment=os.getenv('VERCEL_ENV', 'development'),
        before_send=_sentry_before_send,
        send_default_pii=False,
    )
    logger.info('Sentry error tracking initialized')

# ==================== STUDENT CASE BROWSER ====================
# (Moved below app initialization)
from flask import Flask, render_template, request, jsonify, redirect, url_for, session, send_file, send_from_directory, flash, Response, abort
from models import UserRole
from flask_cors import CORS
from flask_login import LoginManager, login_required, current_user
from flask_migrate import Migrate
from models import db, User, Case, CaseImage, Question, Answer, BodyPart
from models import RevisionSession, RevisionHistory  # STUDENT REVISION: New models for balanced revision
from models import UserQAProgress  # STUDY MODE: SM-2 spaced repetition
from models import ForumMessage, ForumMessageVote, ForumMessageFlag  # Forum models
from models import ClinicalProtocol, OnCallQueryLog, IncidentalFindingCalculator  # Clinical tools
from models import RadiologyTemplate, ReportingAlgorithm  # New split tables (Feb 2026)
from models import ContentRequest  # User content requests (Feb 2026)
from models import RadiologyPearl  # Radiology pearls from teaching points
from models import ContentIntelligence, UserGeneratedIntelligence  # Intelligence layer
from models import case_algorithm_links, case_template_links, case_pearl_links, case_calculator_links, case_learning_links, case_reference_links, content_links, related_cases  # Knowledge linking + association tables
from models import PiiOverrideLog  # PII guard audit trail
from auth import auth_bp
from backup_routes import backup_bp
from admin_routes import admin_bp
from admin_enrichment_routes import enrichment_bp
from notes_integration_routes import notes_bp
from resources_routes import resources_bp
from reference_image_routes import reference_image_bp
# AJCC TNM Module - imports blueprints from the reusable module
from ajcc_tnm import get_blueprints, init_app as init_ajcc_tnm
admin_tnm_bp, tnm_bp = get_blueprints()
# TNM Calculator - standalone clinical-grade calculator module
from tnm_calculator.routes import tnm_calc_bp
from case_dicom_viewer import init_app as init_case_dicom, get_blueprint as get_case_dicom_bp
from protocol_routes import protocol_bp
from reporting_routes import reporting_bp
from radiology_tools import if_bp
from ai_prelim import AiPrelimError, generate_prelim_case_data
from datetime import datetime
from sqlalchemy.pool import NullPool
from io import BytesIO
import mimetypes
import json

# Cloudinary configuration for forum image uploads
import cloudinary
import cloudinary.uploader

cloudinary.config(
    cloud_name=os.environ.get('CLOUDINARY_CLOUD_NAME'),
    api_key=os.environ.get('CLOUDINARY_API_KEY'),
    api_secret=os.environ.get('CLOUDINARY_API_SECRET'),
    secure=True
)

app = Flask(__name__,
    template_folder=os.path.join(os.path.dirname(__file__), 'templates'),
    static_folder=os.path.join(os.path.dirname(__file__), 'static')
)

# Make utcnow available in all Jinja templates (for trial expiry checks etc.)
app.jinja_env.globals['utcnow'] = lambda: datetime.utcnow()

# Jinja filter: strip <style> and <script> tags from HTML content
# Prevents AI-generated or user-entered content from injecting global CSS/JS
import re as _re
@app.template_filter('strip_unsafe_tags')
def strip_unsafe_tags(html_content):
    if not html_content:
        return html_content
    html_content = _re.sub(r'<style[^>]*>.*?</style>', '', html_content, flags=_re.DOTALL | _re.IGNORECASE)
    html_content = _re.sub(r'<script[^>]*>.*?</script>', '', html_content, flags=_re.DOTALL | _re.IGNORECASE)
    return html_content

# CORS: restrict to production domain; allow all in local dev
if os.getenv('CORS_ORIGINS'):
    _cors_origins = [o.strip() for o in os.getenv('CORS_ORIGINS').split(',')]
elif os.getenv('VERCEL_ENV') == 'production':
    _cors_origins = ["https://www.radinsights.xyz", "https://radinsights.xyz"]
else:
    _cors_origins = ["*"]  # Local dev: allow all

CORS(app, resources={
    r"/api/*": {
        "origins": _cors_origins,
        "methods": ["GET", "POST", "PUT", "DELETE", "OPTIONS"],
        "allow_headers": ["Content-Type"]
    }
})

# DB-backed rate limiting — persists across serverless cold starts
def check_rate_limit(key, endpoint, max_hits, window_seconds):
    """Check and record a rate limit hit. Returns (allowed, remaining) or (False, 0) if exceeded."""
    if app.testing:
        return True, max_hits  # Skip in test environment
    from models import RateLimitEntry, db as _db
    from datetime import datetime, timedelta
    try:
        cutoff = datetime.utcnow() - timedelta(seconds=window_seconds)
        count = RateLimitEntry.query.filter(
            RateLimitEntry.key == key,
            RateLimitEntry.endpoint == endpoint,
            RateLimitEntry.hit_at >= cutoff
        ).count()
        if count >= max_hits:
            return False, 0
        _db.session.add(RateLimitEntry(key=key, endpoint=endpoint))
        _db.session.commit()
        return True, max_hits - count - 1
    except Exception as e:
        _db.session.rollback()
        logger.error(f"Rate limit check error: {e}")
        return True, max_hits  # Fail open — don't block on DB errors

# Ensure instance folder exists
instance_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
try:
    os.makedirs(instance_path, exist_ok=True)
except Exception as e:
    logger.warning(f"Could not create instance folder: {e}")
    instance_path = '/tmp'

# Configuration
# Set USE_LOCAL_DB=1 in .env.local to force SQLite for faster local startup
# Set USE_POOLED_DB=1 in .env.local to prefer Neon pooled URL (avoids "postgres message too large" with direct connection)
# Production (Vercel) uses PostgreSQL (Neon)
USE_LOCAL_DB = os.getenv('USE_LOCAL_DB', '').strip() in ('1', 'true', 'yes')
USE_POOLED_DB = os.getenv('USE_POOLED_DB', '').strip() in ('1', 'true', 'yes')
if USE_LOCAL_DB:
    DATABASE_URL = None
else:
    # Prefer pooled URL when USE_POOLED_DB=1 (fixes "postgres message too large" on local with Neon direct)
    if USE_POOLED_DB:
        DATABASE_URL = (
            os.getenv('DATABASE_URL')
            or os.getenv('POSTGRES_URL')
            or os.getenv('DATABASE_POSTGRES_URL')
            or os.getenv('DATABASE_POSTGRES_URL_NON_POOLING')
            or os.getenv('POSTGRES_URL_NON_POOLING')
            or os.getenv('frcr_revision_db_DATABASE_URL')
            or os.getenv('frcr_revision_db_POSTGRES_URL_NON_POOLING')
        )
    else:
        DATABASE_URL = (
            os.getenv('DATABASE_POSTGRES_URL_NON_POOLING')
            or os.getenv('POSTGRES_URL_NON_POOLING')
            or os.getenv('DATABASE_URL')
            or os.getenv('POSTGRES_URL')
            or os.getenv('DATABASE_POSTGRES_URL')
            or os.getenv('frcr_revision_db_POSTGRES_URL_NON_POOLING')
            or os.getenv('frcr_revision_db_DATABASE_URL')
        )

if DATABASE_URL:
    # Sanitize: strip embedded newlines and literal \n (common when loading from .env)
    DATABASE_URL = DATABASE_URL.strip().replace('\n', '').replace('\r', '').replace('\\n', '')
    # PostgreSQL on Vercel or external
    # Log the host only: the URL carries the password.
    logger.info("Using PostgreSQL host: %s", DATABASE_URL.split('@', 1)[-1].split('/', 1)[0])
    # Handle both postgres:// and postgresql:// schemes
    db_uri = DATABASE_URL.replace('postgres://', 'postgresql://')
    
    # Remove unsupported query parameters (pgbouncer, supa, etc.) that cause psycopg2 errors
    # Some providers add query params not recognized by psycopg2
    from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
    
    try:
        parsed = urlparse(db_uri)
        if parsed.query:
            # Parse query parameters
            params = parse_qs(parsed.query, keep_blank_values=True)
            # Remove unsupported parameters
            unsupported_params = ['supa', 'pgbouncer', 'supabase']
            for param in unsupported_params:
                params.pop(param, None)
            # Sanitize values (strip newlines and literal \n from .env)
            params = {k: [v.strip().replace('\n', '').replace('\r', '').replace('\\n', '') for v in vals] for k, vals in params.items()}
            # Rebuild query string
            new_query = urlencode(params, doseq=True) if params else ''
            # Rebuild URL
            db_uri = urlunparse((
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                parsed.params,
                new_query,
                parsed.fragment
            ))
    except Exception as e:
        pass  # URL parsing failed, use original db_uri
    
    # Enforce SSL for PostgreSQL connections (required for UK GDPR compliance)
    if 'sslmode' not in db_uri:
        separator = '&' if '?' in db_uri else '?'
        db_uri = db_uri + separator + 'sslmode=require'

    app.config['SQLALCHEMY_DATABASE_URI'] = db_uri

    # For serverless environments (Vercel), disable connection pooling
    # Each function invocation should create and close its own connection
    if os.getenv('VERCEL'):
        logger.info("Serverless environment detected - using NullPool")
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
            'poolclass': NullPool,  # No connection pooling for serverless
            'pool_pre_ping': True,  # Verify connections before using
        }
else:
    # No PostgreSQL URL resolved. On Vercel, refuse to fall back to SQLite:
    # the serverless filesystem is ephemeral, so writes would silently vanish
    # between invocations (this is what made edits/images disappear). Fail loudly
    # instead so a missing DATABASE_URL is caught at deploy time, not in prod data.
    if os.getenv('VERCEL') or os.getenv('VERCEL_ENV'):
        raise RuntimeError(
            "No database URL resolved in this Vercel environment. Refusing to fall "
            "back to ephemeral SQLite (data would be lost between requests). Set "
            "DATABASE_URL or DATABASE_POSTGRES_URL_NON_POOLING in the Vercel project "
            "environment variables."
        )
    # SQLite for local development
    logger.info(f"Using SQLite: {instance_path}/RadInsights_db.db")
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{os.path.join(instance_path, "RadInsights_db.db")}'
# SECURITY: SECRET_KEY hardening — no insecure defaults
_secret_key = os.getenv('SECRET_KEY')
if not _secret_key:
    if os.getenv('VERCEL') or os.getenv('VERCEL_ENV'):
        raise RuntimeError(
            "FATAL: SECRET_KEY environment variable is not set. "
            "This is required in production. Set it in Vercel environment variables."
        )
    else:
        # Local dev only: generate random ephemeral key (sessions won't persist across restarts)
        import secrets as _secrets
        _secret_key = _secrets.token_hex(32)
        print("[WARNING] SECRET_KEY not set — using random ephemeral key (local dev only)")
else:
    logger.info("SECRET_KEY is set")
app.config['SECRET_KEY'] = _secret_key
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# R2 stack upload: allow large multipart (1000+ images × ~1MB ≈ 1GB)
app.config['MAX_CONTENT_LENGTH'] = int(os.getenv('MAX_UPLOAD_MB', '1024')) * 1024 * 1024

# Only set SECURE in production (HTTPS). For localhost/HTTP, must be False or cookies won't be sent.
app_url = os.getenv('APP_URL', '') or os.getenv('VERCEL_URL', '')
is_local_http = 'localhost' in app_url or '127.0.0.1' in app_url or app_url.startswith('http://')
is_production = not is_local_http and (os.getenv('VERCEL_ENV') == 'production' or 'vercel.app' in app_url)

# Session cookie configuration (for regular sessions)
app.config['SESSION_COOKIE_SECURE'] = is_production  # HTTPS only in production; False for localhost
app.config['SESSION_COOKIE_HTTPONLY'] = True  # No JavaScript access
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # CSRF protection
app.config['SESSION_COOKIE_NAME'] = 'frcr_session'  # Explicit name
app.config['PERMANENT_SESSION_LIFETIME'] = 1800  # 30 minutes session timeout

# Flask-Login "Remember Me" cookie configuration
# These settings control persistent login when user checks "Remember Me"
from datetime import timedelta
app.config['REMEMBER_COOKIE_DURATION'] = timedelta(days=7)  # 7 days if "Remember Me" checked
app.config['REMEMBER_COOKIE_SECURE'] = is_production  # HTTPS only in production; False for localhost
app.config['REMEMBER_COOKIE_HTTPONLY'] = True  # No JavaScript access
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'  # CSRF protection
app.config['REMEMBER_COOKIE_NAME'] = 'frcr_remember'  # Explicit name

logger.info(f"SECURE={app.config['SESSION_COOKIE_SECURE']} (local_http={is_local_http}), REMEMBER_DAYS={app.config['REMEMBER_COOKIE_DURATION'].days}")

# Initialize database
db.init_app(app)

# Slow query logging — log queries taking > 1 second
import time as _time
from sqlalchemy import event as _sa_event

def _setup_slow_query_logging(app_instance):
    """Attach slow query listeners once engine is available."""
    engine = db.engine

    @_sa_event.listens_for(engine, "before_cursor_execute", named=True)
    def _before_cursor_execute(**kw):
        kw['context']._query_start_time = _time.monotonic()

    @_sa_event.listens_for(engine, "after_cursor_execute", named=True)
    def _after_cursor_execute(**kw):
        elapsed = _time.monotonic() - getattr(kw['context'], '_query_start_time', _time.monotonic())
        if elapsed > 1.0:
            _slow_logger = logging.getLogger('slow_query')
            _slow_logger.warning(f"Slow query ({elapsed:.2f}s): {kw['statement'][:200]}")

with app.app_context():
    try:
        _setup_slow_query_logging(app)
    except Exception as e:
        logger.warning(f"Slow query logging setup skipped: {e}")

# Initialize Flask-Migrate for Alembic migrations
migrate = Migrate(app, db)

# Initialize Flask-Login
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'auth.login'
login_manager.login_message = 'Please log in to continue'

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))

@login_manager.unauthorized_handler
def unauthorized():
    """Handle unauthorized access - return JSON for API/fetch, else redirect to login"""
    from flask import redirect, url_for, request
    # Return JSON for API requests (fetch, XHR, or Accept: application/json)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'error': 'Login required'}), 401
    if request.headers.get('Accept', '').lower().find('application/json') >= 0:
        return jsonify({'error': 'Login required'}), 401
    path = (request.path or '').strip()
    if path.startswith('/api/') or path.startswith('/case-dicom-viewer/api/'):
        return jsonify({'error': 'Login required'}), 401
    return redirect(url_for('auth.login'))


# ==================== INITIALIZATION HELPER FUNCTIONS ====================
# These functions MUST be defined before they are called in app.app_context()


def _ensure_superadmin_exists():
    """
    Ensure superadmin account exists. Creates one with a secure random password
    if it doesn't exist. The password is only shown once in the console/logs
    on first creation and should be changed immediately.
    
    SECURITY: Password is generated using cryptographically secure random bytes.
    It is NOT stored in code and is only displayed once at creation time.
    """
    import secrets
    import string
    from sqlalchemy import text
    
    SUPERADMIN_EMAIL = "lotusheart2016@gmail.com"
    
    # Clear any failed transactions from previous operations
    try:
        db.session.rollback()
    except Exception:
        pass
    
    # Use raw SQL to check if superadmin exists (avoids model column mismatch during migrations)
    try:
        result = db.session.execute(
            text('SELECT COUNT(*) FROM "user" WHERE email = :email'),
            {"email": SUPERADMIN_EMAIL}
        ).scalar()
        if result and result > 0:
            # Ensure the superadmin flag is set (for existing users before this feature)
            try:
                db.session.execute(
                    text('UPDATE "user" SET is_superadmin = true WHERE email = :email AND (is_superadmin IS NULL OR is_superadmin = false)'),
                    {"email": SUPERADMIN_EMAIL}
                )
                db.session.commit()
            except Exception:
                db.session.rollback()  # Clear failed transaction
            logger.info(f"Superadmin exists: {SUPERADMIN_EMAIL}")
            return
    except Exception as e:
        # Table doesn't exist yet or other error
        logger.warning(f"Check superadmin error (may be normal): {e}")
        db.session.rollback()
        return  # Don't try to create if we can't even check
    
    # Generate a cryptographically secure random password
    # 16 characters with uppercase, lowercase, digits, and special chars
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    password = ''.join(secrets.choice(alphabet) for _ in range(16))
    
    try:
        # Create superadmin user with is_superadmin=True
        superadmin = User(
            email=SUPERADMIN_EMAIL,
            full_name="Super Admin",
            role=UserRole.ADMIN,
            is_superadmin=True,  # This is THE superadmin
            is_active=True,
            is_deleted=False
        )
        superadmin.set_password(password)
        
        db.session.add(superadmin)
        db.session.commit()
        
        # Log password ONCE - this is the only time it will be visible
        logger.info(
            "\n" + "=" * 60 +
            "\nSUPERADMIN ACCOUNT CREATED" +
            "\n" + "=" * 60 +
            f"\n  Email:    {SUPERADMIN_EMAIL}" +
            f"\n  Password: {password}" +
            f"\n  Role:     SUPERADMIN (highest privileges)" +
            "\n" + "=" * 60 +
            "\n  SAVE THIS PASSWORD NOW - IT WILL NOT BE SHOWN AGAIN!" +
            "\n  Change this password immediately after first login." +
            "\n" + "=" * 60
        )
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error creating superadmin: {e}")


def _seed_ajcc_data_if_needed():
    """
    Auto-seed AJCC body sections and disease sites if the tables are empty.
    This ensures TNM functionality works on fresh deployments.
    """
    from models import AJCCBodySection, AJCCDiseaseSite
    from sqlalchemy import text
    
    # Clear any failed transactions
    try:
        db.session.rollback()
    except Exception:
        pass
    
    # Body sections - Complete AJCC 8th Edition
    BODY_SECTIONS = [
        ("Head and Neck", "head-and-neck"),
        ("Upper Gastrointestinal Tract", "upper-gastrointestinal-tract"),
        ("Lower Gastrointestinal Tract", "lower-gastrointestinal-tract"),
        ("Hepatobiliary System", "hepatobiliary-system"),
        ("Neuroendocrine Tumors", "neuroendocrine-tumors"),
        ("Thorax", "thorax"),
        ("Bone", "bone"),
        ("Soft Tissue Sarcoma", "soft-tissue-sarcoma"),
        ("Skin", "skin"),
        ("Breast", "breast"),
        ("Female Reproductive Organs", "female-reproductive-organs"),
        ("Male Genital Organs", "male-genital-organs"),
        ("Urinary Tract", "urinary-tract"),
        ("Ophthalmic Sites", "ophthalmic-sites"),
        ("Central Nervous System", "central-nervous-system"),
        ("Endocrine System", "endocrine-system"),
        ("Hematologic Malignancies", "hematologic-malignancies"),
    ]
    
    # Disease sites by section - AJCC Cancer Staging Manual 8th Edition
    # Slugs must match existing database entries to avoid duplicates
    DISEASE_SITES = {
        # Head and Neck (11 sites)
        "head-and-neck": [
            ("Staging Principles of Head and Neck Cancers", "staging-head-and-neck-cancers", "head-and-neck/staging-head-and-neck-cancers/introduction-and-overview-of-key-concepts"),
            ("Oral Cavity", "oral-cavity", "head-and-neck/oral-cavity"),
            ("Salivary Glands", "salivary-glands", "head-and-neck/salivary-glands"),
            ("Oropharynx (HPV-Associated)", "oropharynx-hpv-associated", "head-and-neck/oropharynx-hpv-associated"),
            ("Oropharynx (HPV-Independent) and Hypopharynx", "oropharynx-hpv-independent-and-hypopharynx", "head-and-neck/oropharynx-hpv-independent-and-hypopharynx"),
            ("Nasopharynx", "nasopharynx", "head-and-neck/nasopharynx"),
            ("Larynx", "larynx", "head-and-neck/larynx"),
            ("Nasal Cavity and Paranasal Sinuses", "nasal-cavity-and-paranasal-sinuses", "head-and-neck/nasal-cavity-and-paranasal-sinuses"),
            ("Mucosal Melanoma of the Head and Neck", "mucosal-melanoma-of-the-head-and-neck", "head-and-neck/mucosal-melanoma-of-the-head-and-neck"),
            ("Cutaneous Carcinoma of the Head and Neck", "cutaneous-carcinoma-of-the-head-and-neck", "head-and-neck/cutaneous-carcinoma-of-the-head-and-neck"),
            ("Cervical Lymph Nodes and Unknown Primary Tumors of the Head and Neck", "cervical-lymph-nodes-and-unknown-primary-tumors-of-the-head-and-neck", "head-and-neck/cervical-lymph-nodes-and-unknown-primary-tumors-of-the-head-and-neck"),
        ],
        # Upper Gastrointestinal Tract (3 sites)
        "upper-gastrointestinal-tract": [
            ("Esophagus and Esophagogastric Junction", "esophagus-and-esophagogastric-junction", "upper-gastrointestinal-tract/esophagus-and-esophagogastric-junction"),
            ("Stomach", "stomach", "upper-gastrointestinal-tract/stomach"),
            ("Small Intestine", "small-intestine", "upper-gastrointestinal-tract/small-intestine"),
        ],
        # Lower Gastrointestinal Tract (3 sites)
        "lower-gastrointestinal-tract": [
            ("Appendix", "appendix", "lower-gastrointestinal-tract/appendix"),
            ("Colon and Rectum", "colon-and-rectum", "lower-gastrointestinal-tract/colon-and-rectum"),
            ("Anus", "anus", "lower-gastrointestinal-tract/anus"),
        ],
        # Hepatobiliary System (7 sites)
        "hepatobiliary-system": [
            ("Liver", "liver", "hepatobiliary-system/liver"),
            ("Intrahepatic Bile Ducts", "intrahepatic-bile-ducts", "hepatobiliary-system/intrahepatic-bile-ducts"),
            ("Perihilar Bile Ducts", "perihilar-bile-ducts", "hepatobiliary-system/perihilar-bile-ducts"),
            ("Distal Bile Duct", "distal-bile-duct", "hepatobiliary-system/distal-bile-duct"),
            ("Ampulla of Vater", "ampulla-of-vater", "hepatobiliary-system/ampulla-of-vater"),
            ("Gallbladder", "gallbladder", "hepatobiliary-system/gallbladder"),
            ("Exocrine Pancreas", "exocrine-pancreas", "hepatobiliary-system/exocrine-pancreas"),
        ],
        # Neuroendocrine Tumors (6 sites)
        "neuroendocrine-tumors": [
            ("Neuroendocrine Tumors of the Stomach", "neuroendocrine-tumors-of-the-stomach", "neuroendocrine-tumors/neuroendocrine-tumors-of-the-stomach"),
            ("Neuroendocrine Tumors of the Duodenum and Ampulla of Vater", "neuroendocrine-tumors-of-the-duodenum-and-ampulla-of-vater", "neuroendocrine-tumors/neuroendocrine-tumors-of-the-duodenum-and-ampulla-of-vater"),
            ("Neuroendocrine Tumors of the Jejunum and Ileum", "neuroendocrine-tumors-of-the-jejunum-and-ileum", "neuroendocrine-tumors/neuroendocrine-tumors-of-the-jejunum-and-ileum"),
            ("Neuroendocrine Tumors of the Appendix", "neuroendocrine-tumors-of-the-appendix", "neuroendocrine-tumors/neuroendocrine-tumors-of-the-appendix"),
            ("Neuroendocrine Tumors of the Colon and Rectum", "neuroendocrine-tumors-of-the-colon-and-rectum", "neuroendocrine-tumors/neuroendocrine-tumors-of-the-colon-and-rectum"),
            ("Neuroendocrine Tumors of the Pancreas", "neuroendocrine-tumors-of-the-pancreas", "neuroendocrine-tumors/neuroendocrine-tumors-of-the-pancreas"),
        ],
        # Thorax (3 sites)
        "thorax": [
            ("Lung", "lung", "thorax/lung"),
            ("Diffuse Pleural Mesothelioma", "diffuse-pleural-mesothelioma", "thorax/diffuse-pleural-mesothelioma"),
            ("Thymus", "thymus", "thorax/thymus"),
        ],
        # Bone (1 site)
        "bone": [
            ("Bone", "bone", "bone/bone"),
        ],
        # Soft Tissue Sarcoma (7 sites)
        "soft-tissue-sarcoma": [
            ("Introduction to Soft Tissue Sarcoma", "introduction-to-soft-tissue-sarcoma", "soft-tissue-sarcoma/introduction-to-soft-tissue-sarcoma/introduction-to-soft-tissue-sarcoma"),
            ("Soft Tissue Sarcoma of the Head and Neck", "soft-tissue-sarcoma-of-the-head-and-neck", "soft-tissue-sarcoma/soft-tissue-sarcoma-of-the-head-and-neck"),
            ("Soft Tissue Sarcoma of the Trunk and Extremities", "soft-tissue-sarcoma-of-the-trunk-and-extremities", "soft-tissue-sarcoma/soft-tissue-sarcoma-of-the-trunk-and-extremities"),
            ("Soft Tissue Sarcoma of the Abdomen and Thoracic Visceral Organs", "soft-tissue-sarcoma-of-the-abdomen-and-thoracic-visceral-organs", "soft-tissue-sarcoma/soft-tissue-sarcoma-of-the-abdomen-and-thoracic-visceral-organs"),
            ("Soft Tissue Sarcoma of the Retroperitoneum", "soft-tissue-sarcoma-of-the-retroperitoneum", "soft-tissue-sarcoma/soft-tissue-sarcoma-of-the-retroperitoneum"),
            ("Soft Tissue Sarcoma - Unusual Histologies and Sites", "soft-tissue-sarcoma-unusual-histologies-and-sites", "soft-tissue-sarcoma/soft-tissue-sarcoma-unusual-histologies-and-sites"),
            ("Gastrointestinal Stromal Tumor", "gastrointestinal-stromal-tumor", "soft-tissue-sarcoma/gastrointestinal-stromal-tumor"),
        ],
        # Skin (2 sites)
        "skin": [
            ("Melanoma of the Skin", "melanoma-of-the-skin", "skin/melanoma-of-the-skin"),
            ("Merkel Cell Carcinoma", "merkel-cell-carcinoma", "skin/merkel-cell-carcinoma"),
        ],
        # Breast (1 site)
        "breast": [
            ("Breast", "breast", "breast/breast"),
        ],
        # Female Reproductive Organs (7 sites)
        "female-reproductive-organs": [
            ("Vulva", "vulva", "female-reproductive-organs/vulva"),
            ("Vagina", "vagina", "female-reproductive-organs/vagina"),
            ("Cervix Uteri", "cervix-uteri", "female-reproductive-organs/cervix-uteri"),
            ("Corpus Uteri: Carcinoma and Carcinosarcoma", "corpus-uteri-carcinoma-and-carcinosarcoma", "female-reproductive-organs/corpus-uteri-carcinoma-and-carcinosarcoma"),
            ("Corpus Uteri Sarcoma", "corpus-uteri-sarcoma", "female-reproductive-organs/corpus-uteri-sarcoma"),
            ("Ovary, Fallopian Tube, and Primary Peritoneal Carcinoma", "ovary-fallopian-tube-and-primary-peritoneal-carcinoma", "female-reproductive-organs/ovary-fallopian-tube-and-primary-peritoneal-carcinoma"),
            ("Gestational Trophoblastic Neoplasms", "gestational-trophoblastic-neoplasms", "female-reproductive-organs/gestational-trophoblastic-neoplasms"),
        ],
        # Male Genital Organs (3 sites)
        "male-genital-organs": [
            ("Penis", "penis", "male-genital-organs/penis"),
            ("Prostate", "prostate", "male-genital-organs/prostate"),
            ("Testis", "testis", "male-genital-organs/testis"),
        ],
        # Urinary Tract (4 sites)
        "urinary-tract": [
            ("Kidney", "kidney", "urinary-tract/kidney"),
            ("Renal Pelvis and Ureter", "renal-pelvis-and-ureter", "urinary-tract/renal-pelvis-and-ureter"),
            ("Urinary Bladder", "urinary-bladder", "urinary-tract/urinary-bladder"),
            ("Urethra", "urethra", "urinary-tract/urethra"),
        ],
        # Ophthalmic Sites (8 sites)
        "ophthalmic-sites": [
            ("Conjunctival Carcinoma", "conjunctival-carcinoma", "ophthalmic-sites/conjunctival-carcinoma"),
            ("Conjunctival Melanoma", "conjunctival-melanoma", "ophthalmic-sites/conjunctival-melanoma"),
            ("Eyelid Carcinoma", "eyelid-carcinoma", "ophthalmic-sites/eyelid-carcinoma"),
            ("Lacrimal Gland Carcinoma", "lacrimal-gland-carcinoma", "ophthalmic-sites/lacrimal-gland-carcinoma"),
            ("Ocular Adnexal Lymphoma", "ocular-adnexal-lymphoma", "ophthalmic-sites/ocular-adnexal-lymphoma"),
            ("Orbital Sarcoma", "orbital-sarcoma", "ophthalmic-sites/orbital-sarcoma"),
            ("Retinoblastoma", "retinoblastoma", "ophthalmic-sites/retinoblastoma"),
            ("Uveal Melanoma", "uveal-melanoma", "ophthalmic-sites/uveal-melanoma"),
        ],
        # Central Nervous System (1 site)
        "central-nervous-system": [
            ("Brain and Spinal Cord", "brain-and-spinal-cord", "central-nervous-system/brain-and-spinal-cord"),
        ],
        # Endocrine System (5 sites)
        "endocrine-system": [
            ("Thyroid: Differentiated and Anaplastic Carcinoma", "throid-differentiated-and-anaplastic-carcinoma", "endocrine-system/throid-differentiated-and-anaplastic-carcinoma"),
            ("Thyroid - Medullary", "thyroid-medullary", "endocrine-system/thyroid-medullary"),
            ("Parathyroid", "parathyroid", "endocrine-system/parathyroid"),
            ("Adrenal Cortical Carcinoma", "adrenal-cortical-carcinoma", "endocrine-system/adrenal-cortical-carcinoma"),
            ("Adrenal Neuroendocrine Tumors", "adrenal-neuroendocrine-tumors", "endocrine-system/adrenal-neuroendocrine-tumors"),
        ],
        # Hematologic Malignancies (6 sites)
        "hematologic-malignancies": [
            ("Introduction to Hematologic Malignancies", "introduction-to-hematologic-malignancies", "hematologic-malignancies/introduction-to-hematologic-malignancies/introduction-to-hematologic-malignancies"),
            ("Hodgkin and Non-Hodgkin Lymphomas", "hodgkin-and-non-hodgkin-lymphomas", "hematologic-malignancies/hodgkin-and-non-hodgkin-lymphomas"),
            ("Pediatric Hodgkin and Non-Hodgkin Lymphomas", "pediatric-hodgkin-and-non-hodgkin-lymphomas", "hematologic-malignancies/pediatric-hodgkin-and-non-hodgkin-lymphomas"),
            ("Primary Cutaneous Lymphomas", "primary-cutaneous-lymphomas", "hematologic-malignancies/primary-cutaneous-lymphomas"),
            ("Plasma Cell Myeloma and Plasma Cell Disorders", "plasma-cell-myeloma-and-plasma-cell-disorders", "hematologic-malignancies/plasma-cell-myeloma-and-plasma-cell-disorders"),
            ("Leukemia: Unspecified or Other Type", "leukemia", "hematologic-malignancies/leukemia"),
        ],
    }
    
    # Use raw SQL for count to avoid model column mismatch during migrations
    try:
        existing_sections = db.session.execute(text("SELECT COUNT(*) FROM ajcc_body_section")).scalar() or 0
        existing_sites = db.session.execute(text("SELECT COUNT(*) FROM ajcc_disease_site")).scalar() or 0
    except Exception as e:
        # Tables don't exist yet
        logger.warning(f"AJCC tables check error (may be normal): {e}")
        db.session.rollback()
        existing_sections = 0
        existing_sites = 0
    
    # Count expected disease sites
    expected_sites = sum(len(diseases) for diseases in DISEASE_SITES.values())
    
    # Check if we need to add missing entries or cleanup duplicates
    # Always run if counts don't match exactly (duplicates can inflate count)
    if existing_sections == len(BODY_SECTIONS) and existing_sites == expected_sites:
        logger.info(f"AJCC data complete: {existing_sections} sections, {existing_sites} sites")
        return
    
    logger.info(f"Syncing AJCC data (have {existing_sections}/{len(BODY_SECTIONS)} sections, {existing_sites}/{expected_sites} sites)...")
    
    try:
        # Seed body sections
        section_map = {}
        for name, slug in BODY_SECTIONS:
            existing = AJCCBodySection.query.filter_by(slug=slug).first()
            if not existing:
                section = AJCCBodySection(section_name=name, slug=slug)
                db.session.add(section)
                db.session.flush()
                section_map[slug] = section
            else:
                section_map[slug] = existing
        
        # Seed disease sites
        added_sites = 0
        for section_slug, diseases in DISEASE_SITES.items():
            section = section_map.get(section_slug)
            if not section:
                continue
            for disease_name, disease_slug, url_path in diseases:
                # Check by both slug and body_section_id to ensure correct parent
                existing = AJCCDiseaseSite.query.filter_by(
                    slug=disease_slug, 
                    body_section_id=section.id
                ).first()
                if not existing:
                    site = AJCCDiseaseSite(
                        disease_name=disease_name,
                        slug=disease_slug,
                        body_section_id=section.id,
                        ajcc_url_path=url_path
                    )
                    db.session.add(site)
                    added_sites += 1
        
        db.session.commit()
        
        # Cleanup: Remove disease sites with slugs not in the seed data
        # This handles cases where slug changed (e.g., "brain-spinal-cord" -> "brain")
        valid_slugs = set()
        for diseases in DISEASE_SITES.values():
            for _, slug, _ in diseases:
                valid_slugs.add(slug)
        
        # Find and remove orphaned/duplicate entries
        all_sites = AJCCDiseaseSite.query.all()
        removed_sites = 0
        for site in all_sites:
            if site.slug not in valid_slugs:
                # Check if this site has staging data - if so, skip
                if not site.staging_data:
                    db.session.delete(site)
                    removed_sites += 1
                    logger.info(f"Removed orphaned disease site: {site.disease_name} (slug: {site.slug})")
        
        if removed_sites > 0:
            db.session.commit()
        
        final_sections = AJCCBodySection.query.count()
        final_sites = AJCCDiseaseSite.query.count()
        if added_sites > 0 or removed_sites > 0:
            logger.info(f"AJCC updated: +{added_sites} added, -{removed_sites} removed. Total: {final_sections} sections, {final_sites} disease sites")
        else:
            logger.info(f"AJCC complete: {final_sections} sections, {final_sites} disease sites")
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Error seeding AJCC data: {e}")


_CBCT_IMPLANT_CASE_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                       'static', 'data', 'cbct_implant_planning_case.json')

# Dec 2026 chapter rewrite: fingerprints of the FIRST seeded version (commit 408b5eb).
# A stored draft is replaced only if it still matches these exactly, i.e. no admin
# (or peer-review correction) has touched it since seeding.
_CBCT_IMPL_OLD_MARKER = 'Plausibility checks before you sign'
_CBCT_IMPL_OLD_SECTIONS_SHA = 'daa1bf5bdecc4dc62b6ba9ca5d750d853410b956e50825978d66da663c57d198'
_CBCT_IMPL_OLD_QA_SHA = 'd072adf0efcea9cd1fc2387a3435fa12452b69508e124af619bab1cf43305d86'


def _cbct_impl_sha(obj):
    import hashlib
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=True).encode('utf-8')).hexdigest()


def _upgrade_cbct_implant_case_text(case, SQ, SA, SStatus):
    """Replace the first-version article text of an untouched DRAFT with the rewritten chapter.

    Guards, cheapest first: DRAFT status, old marker substring, then exact hash of the
    stored sections (and separately of the stored Q&A). Published or edited rows are
    never changed. After a successful swap the marker is gone, so later cold starts
    stop at the substring check. Figures (_appended_images_html, reference images) are kept.
    """
    if case.status != SStatus.DRAFT or _CBCT_IMPL_OLD_MARKER not in (case.discussion or ''):
        return
    try:
        _stored = json.loads(case.discussion)
    except (TypeError, ValueError):
        return
    if _cbct_impl_sha(_stored.get('sections')) != _CBCT_IMPL_OLD_SECTIONS_SHA:
        logger.info('CBCT implant case: discussion edited since seeding; rewrite not applied')
        return
    if not os.path.exists(_CBCT_IMPLANT_CASE_JSON):
        return
    with open(_CBCT_IMPLANT_CASE_JSON, 'r', encoding='utf-8') as _f:
        _data = json.load(_f)
    _new = _data.get('discussion') or {}
    if not _new.get('sections') or _CBCT_IMPL_OLD_MARKER in json.dumps(_new):
        return
    _stored['diagnosis_summary'] = _new.get('diagnosis_summary', '')
    _stored['sections'] = _new['sections']
    _meta = dict(_stored.get('_meta') or {})
    _meta['generated_at'] = datetime.utcnow().isoformat()
    _stored['_meta'] = _meta
    case.discussion = json.dumps(_stored)

    _qs = SQ.query.filter_by(case_id=case.id).order_by(SQ.question_number).all()
    _as = {a.answer_number: a for a in SA.query.filter_by(case_id=case.id).all()}
    _stored_qa = [[q.question_text.strip(), (_as[q.question_number].answer_text if q.question_number in _as else '').strip()]
                  for q in _qs]
    _new_pairs = [p for p in (_data.get('qa_pairs') or [])
                  if (p.get('question') or '').strip() and (p.get('answer') or '').strip()]
    if (_new_pairs and len(_new_pairs) == len(_qs) and len(_as) == len(_qs)
            and _cbct_impl_sha(_stored_qa) == _CBCT_IMPL_OLD_QA_SHA):
        # Update rows in place (user_qa_progress references question.id, so no delete)
        for _q, _pair in zip(_qs, _new_pairs):
            _q.question_text = _pair['question'].strip()
            _as[_q.question_number].answer_text = _pair['answer'].strip()
    else:
        logger.info('CBCT implant case: Q&A edited since seeding (or count changed); only the discussion was rewritten')
    db.session.commit()
    logger.info('CBCT implant case %s: article rewritten to chapter version', case.case_number)


def _seed_cbct_implant_planning_case():
    """One-time seed (Dec 2026): CBCT implant-planning teaching case as a DRAFT Case.

    Idempotent: keyed on case_number from the JSON file (CBCT-IMPL-001). Costs one
    indexed query per cold start once seeded. The JSON file is read when the row is
    missing, or once when an untouched first-version draft is upgraded to the
    rewritten chapter (see _upgrade_cbct_implant_case_text). After that the DB row
    is the source of truth (edit in admin).
    Note: if the admin deletes this case, the next cold start re-creates it; remove
    this call (or the JSON file) once the case is published.
    """
    from models import (Case as _SCase, CaseStatus as _SStatus, FRCRModule as _SMod,
                        BodyPart as _SBody, AgeGroup as _SAge, Question as _SQ,
                        Answer as _SA, CaseReferenceImage as _SRef)
    _case_number = 'CBCT-IMPL-001'
    try:
        _existing = _SCase.query.filter_by(case_number=_case_number).first()
        if _existing:
            _upgrade_cbct_implant_case_text(_existing, _SQ, _SA, _SStatus)
            return
        if not os.path.exists(_CBCT_IMPLANT_CASE_JSON):
            return
        with open(_CBCT_IMPLANT_CASE_JSON, 'r', encoding='utf-8') as _f:
            _data = json.load(_f)
        _meta_case = _data.get('case') or {}
        _disc = dict(_data.get('discussion') or {})
        _disc['_meta'] = {
            'provider': 'editorial',
            'model': 'curated',
            'generated_at': datetime.utcnow().isoformat(),
        }
        _figs = [f for f in (_data.get('figures') or []) if f.get('source_url') and f.get('attribution')]
        if _figs:
            try:
                from ai_pearl_generator import render_reference_images_html
                _imgs = [{
                    'url': f.get('thumbnail_url') or f['source_url'],
                    'title': f.get('title') or 'Figure',
                    'case_url': f.get('page_url') or f['source_url'],
                    'license': f.get('license', ''),
                    'author': f.get('attribution', ''),
                    'source_domain': f.get('source_domain', ''),
                } for f in _figs]
                _imgs_html = ''
                # render_reference_images_html caps at 5 per card; render in chunks
                for _i in range(0, len(_imgs), 4):
                    _chunk = _imgs[_i:_i + 4]
                    _caps = [f.get('description', '') for f in _figs[_i:_i + 4]]
                    _imgs_html += render_reference_images_html(_chunk, _caps)
                if _imgs_html:
                    _disc['_appended_images_html'] = _imgs_html
            except Exception as _img_err:
                logger.warning('CBCT implant case: figure HTML skipped: %s', _img_err)

        _case = _SCase(
            case_number=_case_number,
            diagnosis=_meta_case.get('diagnosis') or 'CBCT reporting for dental implant planning',
            discussion=json.dumps(_disc),
            module=_SMod[_meta_case.get('module', 'CNS_HEAD_NECK')],
            body_part=_SBody[_meta_case.get('body_part', 'HEAD_NECK')],
            age_group=_SAge[_meta_case.get('age_group', 'ADULT')],
            status=_SStatus.DRAFT,
        )
        db.session.add(_case)
        db.session.flush()

        for _n, _pair in enumerate(_data.get('qa_pairs') or [], start=1):
            _q = (_pair.get('question') or '').strip()
            _a = (_pair.get('answer') or '').strip()
            if not (_q and _a):
                continue
            db.session.add(_SQ(case_id=_case.id, question_number=_n, question_text=_q))
            db.session.add(_SA(case_id=_case.id, answer_number=_n, answer_text=_a))

        _valid_types = ('ct_mri', 'anatomy_diagram', 'concept_diagram')
        for _order, f in enumerate(_figs):
            _src = f['source_url']
            db.session.add(_SRef(
                case_id=_case.id,
                source_url=_src[:1000],
                source_domain=(f.get('source_domain') or 'unknown')[:255],
                thumbnail_url=(f.get('thumbnail_url') or '')[:500] or None,
                image_type=f.get('image_type') if f.get('image_type') in _valid_types else 'ct_mri',
                modality=(f.get('modality') or '')[:50] or None,
                ai_description=f.get('description') or None,
                admin_note=('Source page: ' + f['page_url']) if f.get('page_url') else None,
                license=(f.get('license') or 'CC BY 4.0')[:100],
                attribution=f['attribution'][:500],
                display_order=_order,
            ))
        db.session.commit()
        logger.info('Seeded CBCT implant-planning teaching case %s as DRAFT (id=%s)', _case_number, _case.id)
    except Exception as _seed_err:
        db.session.rollback()
        logger.warning('CBCT implant-planning case seed skipped: %s', _seed_err)


def _migrate_reporting_templates_if_needed():
    """One-time migration: copy rows from legacy reporting_template to new tables.
    Idempotent — only runs if new tables are empty AND old table has data.
    Uses raw SQL so no ORM model is needed for the legacy table."""
    from sqlalchemy import text
    try:
        # Check if legacy table exists
        table_names = sa_inspect(db.engine).get_table_names()
        if 'reporting_template' not in table_names:
            return

        old_count = db.session.execute(text('SELECT COUNT(*) FROM reporting_template')).scalar()
        if old_count == 0:
            return

        rad_count = db.session.execute(text('SELECT COUNT(*) FROM radiology_template')).scalar()
        alg_count = db.session.execute(text('SELECT COUNT(*) FROM reporting_algorithm')).scalar()
        if rad_count > 0 or alg_count > 0:
            return  # Already migrated

        logger.info(f'Copying {old_count} rows from legacy reporting_template...')

        RADIOLOGY_CATEGORIES = {'radiology_template', 'personal_template'}
        rad_added = alg_added = 0

        rows = db.session.execute(text('SELECT * FROM reporting_template')).mappings().all()
        for old in rows:
            if old.get('category') in RADIOLOGY_CATEGORIES:
                origin = 'personal' if old['category'] == 'personal_template' else 'admin'
                new = RadiologyTemplate(
                    slug=old['slug'], title=old['title'], origin=origin,
                    body_section=old.get('body_section'), description=old.get('description'),
                    keywords=old.get('keywords'), template_text=old.get('pacs_report_text'),
                    source_citation=old.get('source_citation'), guideline_version=old.get('guideline_version'),
                    is_available=old.get('is_available', False),
                    is_ai_generated=old.get('is_ai_generated', False),
                    verified_by_user_id=old.get('verified_by_user_id'),
                    verified_at=old.get('verified_at'),
                    generation_prompt=old.get('generation_prompt'), generation_model=old.get('generation_model'),
                    generated_at=old.get('generated_at'), created_by_user_id=old.get('created_by_user_id'),
                    last_edit_note=old.get('last_edit_note'), legacy_id=old['id'],
                )
                if old.get('created_at'):
                    new.created_at = old['created_at']
                if old.get('updated_at'):
                    new.updated_at = old['updated_at']
                db.session.add(new)
                rad_added += 1
            else:
                cat = old.get('category', '')
                if cat in ('smart_reporter_cache', 'ai_generated'):
                    origin = 'user'
                elif cat == 'anatomy':
                    origin = 'anatomy_cache'
                else:
                    origin = 'admin'
                new = ReportingAlgorithm(
                    slug=old['slug'], title=old['title'], origin=origin,
                    category=cat, body_section=old.get('body_section'),
                    description=old.get('description'), keywords=old.get('keywords'),
                    template_html=old.get('template_html'), algorithm_html=old.get('algorithm_html'),
                    source_citation=old.get('source_citation'), guideline_version=old.get('guideline_version'),
                    is_available=old.get('is_available', False),
                    is_ai_generated=old.get('is_ai_generated', False),
                    verified_by_user_id=old.get('verified_by_user_id'),
                    verified_at=old.get('verified_at'),
                    generation_prompt=old.get('generation_prompt'), generation_model=old.get('generation_model'),
                    generated_at=old.get('generated_at'), created_by_user_id=old.get('created_by_user_id'),
                    last_edit_note=old.get('last_edit_note'), legacy_id=old['id'],
                )
                if old.get('created_at'):
                    new.created_at = old['created_at']
                if old.get('updated_at'):
                    new.updated_at = old['updated_at']
                db.session.add(new)
                alg_added += 1

        db.session.commit()
        logger.info(f'Migration done: {rad_added} → radiology_template, {alg_added} → reporting_algorithm')
    except Exception as e:
        db.session.rollback()
        logger.error(f'Error migrating reporting_template: {e}')


# ==================== DATABASE INITIALIZATION ====================

with app.app_context():
    try:
        db.create_all()

        # Add columns that db.create_all() won't add to existing tables
        from sqlalchemy import text, inspect as sa_inspect
        insp = sa_inspect(db.engine)
        _table_names = set(insp.get_table_names())
        _col_cache = {}  # table → set of column names (cached per table)
        def _add_col_if_missing(table, column, col_sql):
            if table not in _table_names:
                return
            if table not in _col_cache:
                _col_cache[table] = {c['name'] for c in insp.get_columns(table)}
            if column not in _col_cache[table]:
                db.session.execute(text(f'ALTER TABLE "{table}" ADD COLUMN {col_sql}'))
                db.session.commit()
                _col_cache[table].add(column)
                logger.info(f'Added column {table}.{column}')

        # -- reporting_template (legacy — keep columns for migration) --
        _add_col_if_missing('reporting_template', 'pacs_report_text', 'pacs_report_text TEXT')
        _add_col_if_missing('reporting_template', 'is_ai_generated', 'is_ai_generated BOOLEAN DEFAULT false NOT NULL')
        _add_col_if_missing('reporting_template', 'verified_by_user_id', 'verified_by_user_id INTEGER')
        _add_col_if_missing('reporting_template', 'verified_at', 'verified_at TIMESTAMP')

        # -- Migrate legacy reporting_template → new tables --
        _migrate_reporting_templates_if_needed()

        # -- Widen String(500) columns to TEXT on both new tables --
        def _widen_col_to_text(table, column):
            """ALTER VARCHAR(500) → TEXT. Idempotent on PostgreSQL (safe to re-run)."""
            try:
                db.session.execute(db.text(
                    f'ALTER TABLE "{table}" ALTER COLUMN {column} TYPE TEXT'
                ))
                db.session.commit()
            except Exception:
                db.session.rollback()
        for _tbl in ['radiology_template', 'reporting_algorithm']:
            for _col in ['description', 'source_citation', 'last_edit_note']:
                _widen_col_to_text(_tbl, _col)

        # -- radiology_template: content_format --
        _add_col_if_missing('radiology_template', 'content_format', "content_format VARCHAR(20) NOT NULL DEFAULT 'plain_text'")

        # -- clinical_protocol --
        _add_col_if_missing('clinical_protocol', 'body_section', 'body_section VARCHAR(100)')
        _add_col_if_missing('clinical_protocol', 'source_url', 'source_url VARCHAR(1000)')
        _add_col_if_missing('clinical_protocol', 'is_published', 'is_published BOOLEAN DEFAULT false NOT NULL')
        _add_col_if_missing('clinical_protocol', 'verified_by_user_id', 'verified_by_user_id INTEGER')
        _add_col_if_missing('clinical_protocol', 'verified_at', 'verified_at TIMESTAMP')
        _add_col_if_missing('clinical_protocol', 'created_by_user_id', 'created_by_user_id INTEGER')
        _add_col_if_missing('clinical_protocol', 'updated_at', 'updated_at TIMESTAMP')
        _widen_col_to_text('clinical_protocol', 'source_citation')

        # -- candidate_note: My Study Notes columns --
        _add_col_if_missing('candidate_note', 'is_starred', 'is_starred BOOLEAN DEFAULT false')
        _add_col_if_missing('candidate_note', 'source_title', 'source_title VARCHAR(200)')
        _add_col_if_missing('candidate_note', 'body_section', 'body_section VARCHAR(50)')
        _add_col_if_missing('candidate_note', 'modality', 'modality VARCHAR(50)')

        # -- note_tags table --
        if 'note_tags' not in _table_names:
            try:
                db.session.execute(db.text('''
                    CREATE TABLE IF NOT EXISTS note_tags (
                        id SERIAL PRIMARY KEY,
                        note_id INTEGER NOT NULL REFERENCES candidate_note(id) ON DELETE CASCADE,
                        tag VARCHAR(50) NOT NULL,
                        user_id INTEGER NOT NULL REFERENCES "user"(id),
                        is_auto BOOLEAN DEFAULT false,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        CONSTRAINT uq_note_tag UNIQUE (note_id, tag)
                    )
                '''))
                db.session.execute(db.text('CREATE INDEX IF NOT EXISTS idx_note_tag ON note_tags (note_id, tag)'))
                db.session.execute(db.text('CREATE INDEX IF NOT EXISTS idx_user_tag ON note_tags (user_id, tag)'))
                db.session.commit()
                logger.info('Created note_tags table')
            except Exception as _e:
                db.session.rollback()
                logger.warning('note_tags table creation: %s', _e)

        # -- One-time: clean test data from notes/highlights/forum (ContentInteract unification) --
        if 'candidate_note' in _table_names:
            _ci_sentinel = db.session.execute(db.text(
                "SELECT id FROM candidate_note WHERE content_type = '__migration_v1__' LIMIT 1"
            )).fetchone()
            if not _ci_sentinel:
                try:
                    db.session.execute(db.text('DELETE FROM forum_message_vote'))
                    db.session.execute(db.text('DELETE FROM forum_message_flag'))
                    db.session.execute(db.text('DELETE FROM forum_message'))
                    db.session.execute(db.text('DELETE FROM note_tags')) if 'note_tags' in _table_names else None
                    db.session.execute(db.text('DELETE FROM text_highlight'))
                    db.session.execute(db.text('DELETE FROM candidate_note'))
                    db.session.execute(db.text(
                        "INSERT INTO candidate_note (user_id, note_text, content_type, content_key) "
                        "VALUES (1, 'ContentInteract unification sentinel', '__migration_v1__', 'sentinel')"
                    ))
                    db.session.commit()
                    logger.info('ContentInteract unification: cleaned test data, inserted sentinel')
                except Exception as _e:
                    db.session.rollback()
                    logger.warning('ContentInteract test data cleanup: %s', _e)

        # -- Backfill content_type/content_key on legacy rows (case_id set, content_type NULL) --
        try:
            db.session.execute(db.text(
                "UPDATE candidate_note SET content_type = 'case', content_key = CAST(case_id AS VARCHAR) "
                "WHERE case_id IS NOT NULL AND content_type IS NULL"
            ))
            db.session.execute(db.text(
                "UPDATE text_highlight SET content_type = 'case', content_key = CAST(case_id AS VARCHAR) "
                "WHERE case_id IS NOT NULL AND content_type IS NULL"
            ))
            db.session.execute(db.text(
                "UPDATE forum_message SET content_type = 'case', content_key = CAST(case_id AS VARCHAR) "
                "WHERE case_id IS NOT NULL AND content_type IS NULL"
            ))
            db.session.commit()
        except Exception as _e:
            db.session.rollback()
            logger.debug('Legacy backfill (may be no-op): %s', _e)

        # -- imaging_protocol --
        _add_col_if_missing('imaging_protocol', 'is_paediatric', 'is_paediatric BOOLEAN DEFAULT false NOT NULL')

        # -- One-time imaging_protocol migrations (rebrand, scrub, PR2/PR4 backfills) --
        # Gate all of these behind a single sentinel check: if ANY admin protocol
        # has the latest sentinel, all migrations have already completed.
        _LATEST_MIGRATION_SENTINEL = '<!-- scrub:koc-ari-v1 -->'
        _migrations_needed = True
        if 'imaging_protocol' in _table_names:
            from models import ImagingProtocol as _IPCheck
            _sample = _IPCheck.query.filter(
                _IPCheck.detailed_protocol_html.contains(_LATEST_MIGRATION_SENTINEL)
            ).limit(1).first()
            if _sample:
                _migrations_needed = False
        else:
            _migrations_needed = False

        if _migrations_needed:
            logger.info('Running one-time imaging_protocol migrations...')

        # -- Rebrand all imaging_protocol source attributions to canonical RadInsights line --
        # Idempotent: the sentinel <!-- src:radinsight-v1 --> marks rows that have
        # already been rewritten so subsequent deploys skip them.
        try:
            _RADINSIGHT_SOURCE_SENTINEL = "<!-- src:radinsight-v1 -->"
            _RADINSIGHT_SOURCE_FOOTER = (
                _RADINSIGHT_SOURCE_SENTINEL
                + "<p class='text-muted small mt-2'><em>Source: "
                + "<strong>RadInsights Protocols</strong> &mdash; enriched by publicly "
                + "available guidelines and resources. Verify against local policy.</em></p>"
            )
            if _migrations_needed and 'imaging_protocol' in _table_names:
                from models import ImagingProtocol as _IP
                _updated = 0
                _existing_source_re = _re.compile(
                    r"<p[^>]*>\s*<em>\s*Sources?:.*?</em>\s*</p>",
                    _re.IGNORECASE | _re.DOTALL,
                )
                for _p in _IP.query.all():
                    _html = _p.detailed_protocol_html or ''
                    if _RADINSIGHT_SOURCE_SENTINEL in _html:
                        continue  # already rebranded
                    # Strip any existing "Sources: ..." footer paragraph
                    _new_html = _existing_source_re.sub('', _html).rstrip()
                    # Append the canonical source footer
                    _p.detailed_protocol_html = _new_html + _RADINSIGHT_SOURCE_FOOTER
                    _updated += 1
                if _updated:
                    db.session.commit()
                    logger.info('Rebranded source attribution on %d imaging protocols', _updated)
        except Exception as _src_err:
            db.session.rollback()
            logger.warning('Imaging protocol source rebrand skipped: %s', _src_err)

        # -- PR1: Add 7 missing imaging protocols (critical content gaps) --
        # SUPERSEDED by PR4 C3 master sync — the 8 PR1 protocols are now in
        # static/data/ct_protocols.json with _origin='radinsights'.
        # Block disabled to avoid slug-collision churn with the master sync.
        # Keeping the code in-place for historical reference / rollback.
        try:
            if False and 'imaging_protocol' in _table_names:
                import json as _json
                from models import ImagingProtocol as _IP

                _PR1_SOURCE_FOOTER = (
                    "<!-- src:radinsight-v1 -->"
                    "<p class='text-muted small mt-2'><em>Source: "
                    "<strong>RadInsights Protocols</strong> &mdash; enriched by publicly "
                    "available guidelines and resources. Verify against local policy.</em></p>"
                )

                def _pr1_html(purpose, prep, contrast, phases, coverage, recon, notes, guidelines):
                    rows = ''.join(
                        f"<tr><td>{ph}</td><td>{cov}</td><td>{tm}</td><td>{rc}</td></tr>"
                        for ph, cov, tm, rc in phases
                    )
                    return (
                        "<div class='vetting-protocol-content'>"
                        f"<p><strong>Purpose:</strong> {purpose}</p>"
                        f"<p><strong>Patient preparation:</strong> {prep}</p>"
                        f"<p><strong>Contrast:</strong> {contrast}</p>"
                        "<h6 class='mt-3'>Acquisition phases</h6>"
                        "<table class='table table-sm vetting-protocol-table'>"
                        "<thead><tr><th>Phase</th><th>Coverage</th><th>Timing</th><th>Reconstructions</th></tr></thead>"
                        f"<tbody>{rows}</tbody></table>"
                        f"<p class='small text-muted mt-2'><strong>Coverage:</strong> {coverage}</p>"
                        f"<p class='small text-muted'><strong>Reconstructions:</strong> {recon}</p>"
                        f"<div class='alert alert-info mt-3 mb-2'><strong>Clinical notes:</strong> {notes}</div>"
                        f"<p class='small mt-2'><strong>Guidelines:</strong> {guidelines}</p>"
                        "</div>" + _PR1_SOURCE_FOOTER
                    )

                _PR1_PROTOCOLS = [
                    # C2 — CT GI Bleed
                    {
                        'slug': 'ct-gi-bleed',
                        'title': 'CT GI Bleed / GI Haemorrhage',
                        'modality': 'CT',
                        'body_section': 'Abdomen/Pelvis',
                        'keywords': 'gi bleed, haematemesis, melena, active bleeding, angiography, abdomen',
                        'shorthand_text': (
                            'CT AP triphasic — non-con + arterial 35 s + PV 70 s. '
                            'No oral contrast. 100–150 mL @ 5 mL/s.'
                        ),
                        'indications': [
                            'Active GI bleeding',
                            'Haematemesis',
                            'Melena / PR bleeding',
                            'Obscure GI bleeding',
                            'Post-endoscopy bleeding',
                        ],
                        'validation': {
                            'requires_egfr': True,
                            'egfr_threshold': 30,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['Radiology Assistant', 'RCR iRefer'],
                        },
                        'html': _pr1_html(
                            purpose='Localisation of active GI bleeding and identification of causative lesion (angiodysplasia, diverticular bleed, tumour, varices).',
                            prep='None. No oral contrast — masks active luminal bleeding.',
                            contrast='100–150 mL Iomeron-400 / Omnipaque-350 @ 5 mL/s via 18G IV. Saline chaser 40 mL.',
                            phases=[
                                ('Non-contrast', 'Diaphragm to symphysis', '-', 'Ax 3 mm'),
                                ('Arterial', 'Diaphragm to symphysis', '35 s (or bolus-trigger aorta 150 HU)', 'Ax/Cor 3 mm'),
                                ('Portal venous', 'Diaphragm to symphysis', '70 s', 'Ax/Cor 3 mm'),
                            ],
                            coverage='Diaphragm to symphysis pubis.',
                            recon='3 mm axial + coronal MPR (bleeding localisation). Thin 1 mm reformats on arterial for angiographic review.',
                            notes='Active extravasation = contrast pooling on arterial phase that INCREASES or CHANGES SHAPE on portal venous phase. Differentiate from high-density enteric contents on non-contrast.',
                            guidelines='Radiology Assistant; RCR iRefer 8th Ed.',
                        ),
                        'special_notes': 'Triphasic protocol (non-contrast essential to exclude pre-existing hyperdense material). No oral contrast — masks bleeding. If CT positive, proceed to mesenteric angiography / embolisation.',
                        'is_emergency': True,
                    },
                    # C3 — CT Brain Dementia
                    {
                        'slug': 'ct-brain-dementia',
                        'title': 'CT Brain — Dementia Assessment',
                        'modality': 'CT',
                        'body_section': 'Brain',
                        'keywords': 'dementia, cognitive decline, alzheimer, hippocampal atrophy, scheltens, mmse',
                        'shorthand_text': (
                            'Plain CT brain + coronal reformats through medial temporal '
                            'lobes for hippocampal atrophy (Scheltens score).'
                        ),
                        'indications': [
                            'Suspected dementia',
                            'Cognitive decline',
                            'MMSE / MoCA decline',
                            'Alzheimer workup',
                            'Rapidly progressive cognitive change',
                        ],
                        'validation': {
                            'requires_egfr': False,
                            'allergy_check_required': False,
                            'pregnancy_check_required': False,
                            'guideline_source': ['NICE NG97', 'Radiology Assistant'],
                        },
                        'html': _pr1_html(
                            purpose='Exclusion of structural cause for cognitive decline (SOL, NPH, chronic SDH, vascular burden) and assessment of medial temporal lobe atrophy when MRI contraindicated or unavailable.',
                            prep='None.',
                            contrast='None.',
                            phases=[
                                ('Plain', 'Vertex to C1', '-', 'Ax 5 mm + Cor 3 mm MTL reformats'),
                            ],
                            coverage='Vertex to C1.',
                            recon='Axial 5 mm standard brain; coronal 3 mm reformat perpendicular to the long axis of the hippocampus for Scheltens medial temporal lobe atrophy score (0–4 per side).',
                            notes='Assess MTL atrophy (Scheltens 0–4), global atrophy, white-matter low density (Fazekas), and vascular burden. MRI is preferred first-line per NICE NG97 (dementia); CT is acceptable when MRI is contraindicated or unavailable.',
                            guidelines='NICE NG97; Radiology Assistant.',
                        ),
                        'special_notes': 'Non-contrast. Include coronal hippocampal reformats (Scheltens score). MRI preferred if available per NICE NG97.',
                        'is_emergency': False,
                    },
                    # C4 — CT Anastomosis Leak
                    {
                        'slug': 'ct-anastomosis-leak',
                        'title': 'CT Anastomosis Leak / Post-Op Bowel',
                        'modality': 'CT',
                        'body_section': 'Abdomen/Pelvis',
                        'keywords': 'anastomotic leak, post-operative, bowel surgery, collection, abscess, rectal contrast',
                        'shorthand_text': (
                            'Rectal water-soluble contrast 50 mL in 750 mL water + '
                            'IV contrast. Non-con + PV 70 s.'
                        ),
                        'indications': [
                            'Post-operative fever / sepsis',
                            'Suspected anastomotic leak',
                            'Bowel surgery complications',
                            'Raised inflammatory markers post-op',
                            'Unexplained ileus post-op',
                        ],
                        'validation': {
                            'requires_egfr': True,
                            'egfr_threshold': 30,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['Radiology Assistant', 'RCR iRefer'],
                        },
                        'html': _pr1_html(
                            purpose='Detection of anastomotic leak, post-operative collection, or abscess following bowel / colorectal surgery.',
                            prep='Rectal tube inserted just prior to scanning. Instill 50 mL water-soluble iodinated contrast diluted in 750 mL water per rectum (for lower anastomoses). For upper GI anastomoses, give oral water-soluble contrast 30 min prior.',
                            contrast='100 mL IV @ 3 mL/s Omnipaque-350 given IMMEDIATELY after rectal contrast instillation (do not delay).',
                            phases=[
                                ('Non-contrast', 'Diaphragm to symphysis', '-', 'Ax 3 mm'),
                                ('Portal venous', 'Diaphragm to symphysis', '70 s post IV', 'Ax/Cor 3 mm'),
                            ],
                            coverage='Diaphragm to symphysis pubis.',
                            recon='Axial 3 mm + coronal 3 mm. Review with generous window for extraluminal gas and contrast tracking.',
                            notes='Rectal contrast assesses luminal integrity of the anastomosis; IV contrast assesses for abscess/collection/wall enhancement. DO NOT delay IV contrast — inject during or immediately after rectal instillation so both contrast phases are captured in one PV acquisition.',
                            guidelines='Radiology Assistant; RCR iRefer 8th Ed.',
                        ),
                        'special_notes': 'Combined rectal + IV protocol. Single PV acquisition after rectal instillation — do not delay.',
                        'is_emergency': True,
                    },
                    # I4 — CT Liver 4-phase (HCC / Post-TACE)
                    {
                        'slug': 'ct-liver-4-phase-hcc',
                        'title': 'CT Liver 4-Phase (HCC / Post-TACE)',
                        'modality': 'CT',
                        'body_section': 'Liver',
                        'keywords': 'hcc, hepatocellular carcinoma, post tace, cirrhosis, li-rads, 4-phase, liver',
                        'shorthand_text': (
                            '4-phase liver — plain + arterial 35 s + portal venous 70 s '
                            '+ equilibrium 180 s. Iomeron-400 @ 5 mL/s.'
                        ),
                        'indications': [
                            'HCC surveillance / characterisation',
                            'Cirrhosis with new liver lesion',
                            'Post-TACE follow-up',
                            'LI-RADS assessment',
                            'Pre-transplant assessment',
                        ],
                        'validation': {
                            'requires_egfr': True,
                            'egfr_threshold': 30,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['Aberdeen Royal Infirmary', 'RCR iRefer', 'LI-RADS'],
                        },
                        'html': _pr1_html(
                            purpose='Characterisation of liver lesions in cirrhotic liver, HCC surveillance, post-TACE evaluation, and LI-RADS reporting. Four phases allow assessment of arterial hyperenhancement and washout.',
                            prep='18G cannula. Water oral contrast 500 mL over 30 min optional.',
                            contrast='100–120 mL Iomeron-400 @ 5 mL/s (high-concentration iodine essential for optimal arterial enhancement per Aberdeen protocol). Saline chaser 40 mL.',
                            phases=[
                                ('Plain', 'Above diaphragm to iliac crest', '-', 'Ax 3 mm'),
                                ('Late arterial', 'Liver only', '35 s (or bolus-trigger + 18 s)', 'Ax/Cor 3 mm'),
                                ('Portal venous', 'Diaphragm to iliac crest', '70 s', 'Ax/Cor 3 mm'),
                                ('Equilibrium / delayed', 'Liver only', '180 s', 'Ax 3 mm'),
                            ],
                            coverage='Plain and PV: diaphragm to iliac crest. Arterial and equilibrium: liver only (dose-sparing).',
                            recon='3 mm axial + coronal; 1 mm arterial thin for LI-RADS.',
                            notes='LI-RADS features: arterial hyperenhancement (APHE), washout in PV/equilibrium, capsule appearance. High-iodine contrast (Iomeron-400) is specified in Aberdeen SOP for optimal arterial characterisation — do not substitute without clinical discussion. For non-cirrhotic livers use standard triphasic (ID 26).',
                            guidelines='Aberdeen Royal Infirmary; RCR iRefer; LI-RADS v2018.',
                        ),
                        'special_notes': 'Four-phase dedicated HCC protocol with Iomeron-400. Distinct from ID 26 (generic triphasic) — use this variant for cirrhotic livers and post-TACE.',
                        'is_emergency': False,
                    },
                    # N2a — CT IAMs
                    {
                        'slug': 'ct-iams-adult',
                        'title': 'CT Internal Auditory Meati (IAMs)',
                        'modality': 'CT',
                        'body_section': 'Head and Neck',
                        'keywords': 'iam, internal auditory meatus, temporal bone, vestibular schwannoma, conductive hearing loss, swansea',
                        'shorthand_text': (
                            'Helical head pre-contrast + helical high-resolution IAMs. '
                            '50 mL hand-inject contrast only if mass suspected.'
                        ),
                        'indications': [
                            'Conductive hearing loss',
                            'Suspected cholesteatoma',
                            'Temporal bone trauma',
                            'Pre-operative IAM assessment',
                            'Vestibular schwannoma (if MRI contraindicated)',
                        ],
                        'validation': {
                            'requires_egfr': False,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['Swansea NHS'],
                        },
                        'html': _pr1_html(
                            purpose='High-resolution CT of the temporal bones and internal auditory meati for bony detail (cholesteatoma, otosclerosis, trauma, canal dehiscence). MRI is first line for vestibular schwannoma.',
                            prep='Remove earrings / metallic head-and-neck jewellery.',
                            contrast='Usually none. If a contrast-enhancing mass is clinically suspected and MRI contraindicated: 50 mL hand-inject water-soluble iodinated contrast.',
                            phases=[
                                ('Helical head', 'Vertex to skull base', '-', 'Ax 1 mm'),
                                ('High-resolution IAMs', 'Petrous temporal bone', '-', 'Ax 0.5 mm + Cor 0.5 mm bone'),
                            ],
                            coverage='Vertex to skull base for head; petrous bones only for high-res IAM acquisition.',
                            recon='Axial 0.5 mm bone kernel + coronal 0.5 mm through IAMs. Include soft-tissue reconstructions for mastoid/middle ear contents.',
                            notes='MRI is first line for vestibular schwannoma and SNHL. CT is the modality of choice for bony detail (cholesteatoma, otosclerosis, trauma, superior canal dehiscence).',
                            guidelines='Swansea NHS.',
                        ),
                        'special_notes': 'Bony detail only. For SNHL / vestibular schwannoma use MRI IAM.',
                        'is_emergency': False,
                    },
                    # N2b — CT Subclavian Angio
                    {
                        'slug': 'ct-subclavian-angio',
                        'title': 'CT Subclavian Angiography',
                        'modality': 'CT',
                        'body_section': 'Cardiovascular',
                        'keywords': 'subclavian, thoracic outlet, angiography, upper limb angio, vascular, swansea',
                        'shorthand_text': (
                            'CTA hyoid to below elbow affected side. Omnipaque-350 '
                            '100 mL @ 4 mL/s. Cannula in CONTRALATERAL arm.'
                        ),
                        'indications': [
                            'Thoracic outlet syndrome',
                            'Subclavian artery stenosis / occlusion',
                            'Upper limb ischaemia',
                            'Pre-operative vascular mapping',
                            'Subclavian steal syndrome',
                        ],
                        'validation': {
                            'requires_egfr': True,
                            'egfr_threshold': 30,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['Swansea NHS'],
                        },
                        'html': _pr1_html(
                            purpose='CT angiographic assessment of the subclavian artery and upper limb vasculature for stenosis, occlusion, dissection, aneurysm, or thoracic outlet compression.',
                            prep=(
                                '18G cannula must be in the <strong>NON-affected</strong> (contralateral) '
                                'arm to avoid streak artefact from concentrated contrast in the affected side. '
                                'Arms positioned for symptom provocation if TOS suspected.'
                            ),
                            contrast='100 mL Omnipaque-350 @ 4 mL/s IV with 40 mL saline chaser. Bolus-trigger on ascending aorta (150 HU threshold).',
                            phases=[
                                ('Arterial', 'Hyoid to below elbow of affected side', 'Bolus-trigger + 8 s', 'Ax 1 mm + Cor/Sag MIP'),
                            ],
                            coverage='Hyoid to below the elbow of the affected side only (dose-sparing).',
                            recon='Axial 1 mm + coronal and sagittal MIP. 3D VRT for clinical communication.',
                            notes='Cannula MUST be in the non-affected arm. For thoracic outlet syndrome consider provocative manoeuvres (arm abduction) per vascular team request. Verify arterial-phase timing carefully — subclavian enhancement can be rapid.',
                            guidelines='Swansea NHS.',
                        ),
                        'special_notes': 'Cannula in non-affected arm. Coverage asymmetric (affected side only).',
                        'is_emergency': False,
                    },
                    # N2c — CT Renal Cyst Characterisation
                    {
                        'slug': 'ct-renal-cyst-characterisation',
                        'title': 'CT Renal Cyst Characterisation',
                        'modality': 'CT',
                        'body_section': 'Abdomen',
                        'keywords': 'renal cyst, bosniak, renal mass, enhancement, swansea',
                        'shorthand_text': (
                            'Pre-contrast through renal area + post-contrast portal '
                            'venous abdomen/pelvis. Measure HU pre vs post.'
                        ),
                        'indications': [
                            'Indeterminate renal lesion on US or prior CT',
                            'Bosniak cyst characterisation',
                            'Complex renal cyst follow-up',
                            'Incidental renal lesion',
                        ],
                        'validation': {
                            'requires_egfr': True,
                            'egfr_threshold': 30,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['Swansea NHS', 'Bosniak 2019'],
                        },
                        'html': _pr1_html(
                            purpose='Bosniak classification of indeterminate renal lesions by measurement of pre- and post-contrast attenuation to confirm enhancement (> 20 HU increase = solid/enhancing).',
                            prep='18G cannula. Fast for 4 h. Water oral contrast 500 mL optional.',
                            contrast='100 mL Omnipaque-350 @ 3 mL/s IV with saline chaser.',
                            phases=[
                                ('Non-contrast', 'Renal area only (dome of diaphragm to iliac crest)', '-', 'Ax 3 mm'),
                                ('Portal venous', 'Diaphragm to symphysis', '70 s', 'Ax/Cor 3 mm'),
                            ],
                            coverage='Non-contrast limited to renal area for dose-sparing. PV phase covers full abdomen/pelvis for staging if malignancy suspected.',
                            recon='Axial 3 mm + coronal 3 mm. ROI measurements of any lesion on both phases using identical size/position.',
                            notes=(
                                'Bosniak 2019 enhancement threshold: &gt; 20 HU increase between pre- and post-contrast '
                                '= definite enhancement (solid component). 10–20 HU change is equivocal — consider MRI. '
                                'Nephrographic/delayed phase not routinely required for Bosniak classification.'
                            ),
                            guidelines='Swansea NHS; Bosniak classification update 2019.',
                        ),
                        'special_notes': 'Pre- and post-contrast HU measurement is the key output. Place ROIs identically on both phases.',
                        'is_emergency': False,
                    },
                ]

                _pr1_added = 0
                for _spec in _PR1_PROTOCOLS:
                    _existing = _IP.query.filter_by(slug=_spec['slug']).first()
                    if _existing:
                        continue
                    _row = _IP(
                        title=_spec['title'],
                        slug=_spec['slug'],
                        modality=_spec['modality'],
                        body_section=_spec['body_section'],
                        keywords=_spec['keywords'],
                        shorthand_text=_spec['shorthand_text'],
                        detailed_protocol_html=_spec['html'],
                        special_notes=_spec['special_notes'],
                        indication_json=_json.dumps(_spec['indications']),
                        validation_json=_json.dumps(_spec['validation']),
                        origin='admin',
                        is_published=True,
                        is_verified=True,
                        is_emergency=_spec.get('is_emergency', False),
                        is_paediatric=False,
                    )
                    db.session.add(_row)
                    _pr1_added += 1
                if _pr1_added:
                    db.session.commit()
                    logger.info('PR1: added %d new imaging protocols', _pr1_added)
        except Exception as _pr1_err:
            db.session.rollback()
            logger.warning('PR1 imaging protocol seed skipped: %s', _pr1_err)

        # -- PR2 / N1: add CT Pulmonary Angiography — Pregnancy imaging protocol --
        # SUPERSEDED by PR4 C3 master sync — now lives in ct_protocols.json.
        try:
            if False and 'imaging_protocol' in _table_names:
                import json as _json2
                from models import ImagingProtocol as _IP2
                _preg_slug = 'ct-pulmonary-angiography-pregnancy'
                if not _IP2.query.filter_by(slug=_preg_slug).first():
                    _preg_html = (
                        "<div class='vetting-protocol-content'>"
                        "<p><strong>Purpose:</strong> Confirmation or exclusion of pulmonary "
                        "embolism in pregnant patients in whom V/Q is unavailable, non-diagnostic, "
                        "or contraindicated. Per NICE NG158, imaging should be guided by the clinical "
                        "probability (Wells) and availability.</p>"
                        "<p><strong>Patient preparation:</strong> 18G cannula in the antecubital "
                        "fossa. Position supine, arms above head. Abdominal bismuth shielding is "
                        "NOT recommended routinely (evidence suggests minimal foetal dose reduction "
                        "with potential for artefact).</p>"
                        "<p><strong>Contrast:</strong> Iomeron-400 / Omnipaque-350, 60–80 mL "
                        "@ 4 mL/s with saline chaser. Iodinated contrast is acceptable in pregnancy "
                        "when clinically indicated (ACR 2025); single maternal dose has no effect "
                        "on neonatal thyroid function.</p>"
                        "<h6 class='mt-3'>Acquisition phases</h6>"
                        "<table class='table table-sm vetting-protocol-table'>"
                        "<thead><tr><th>Phase</th><th>Coverage</th><th>Timing</th>"
                        "<th>Reconstructions</th></tr></thead><tbody>"
                        "<tr><td>Arterial (pulmonary)</td><td>Lung apices to diaphragm</td>"
                        "<td>Bolus-trigger on main pulmonary trunk (150 HU)</td>"
                        "<td>Ax 1 mm + Cor/Sag MPR</td></tr>"
                        "</tbody></table>"
                        "<p class='small text-muted mt-2'><strong>Dose optimisation:</strong> "
                        "Reduce kVp to 100 (or 80 in small patients), use iterative reconstruction, "
                        "limit FOV to the lungs, and avoid a scout abdomen. Typical foetal dose "
                        "&lt; 0.1 mGy — well below the threshold for deterministic risk.</p>"
                        "<div class='alert alert-info mt-3 mb-2'><strong>Clinical notes:</strong> "
                        "Consent the patient for contrast and discuss the low foetal dose. "
                        "Document pregnancy status and clinical justification. Breastfeeding can "
                        "continue without interruption (ACR 2025). Reference: Litmanovich D et al., "
                        "AJR 2009; 193(4): 1109–1112. DOI: 10.2214/AJR.10.5385.</div>"
                        "<p class='small mt-2'><strong>Guidelines:</strong> NICE NG158; ACR Manual "
                        "on Contrast Media 2025; RCR iRefer 8th Ed.</p>"
                        "</div>"
                        "<!-- src:radinsight-v1 -->"
                        "<p class='text-muted small mt-2'><em>Source: <strong>RadInsights Protocols"
                        "</strong> &mdash; enriched by publicly available guidelines and resources. "
                        "Verify against local policy.</em></p>"
                    )
                    _preg_row = _IP2(
                        title='CT Pulmonary Angiography — Pregnancy',
                        slug=_preg_slug,
                        modality='CT',
                        body_section='Thorax',
                        keywords='ctpa, pregnancy, pe, pulmonary embolism, vte, maternal, foetal dose',
                        shorthand_text=(
                            'CTPA in pregnancy — 60–80 mL @ 4 mL/s. kVp 100, IR on, lung coverage '
                            'only, no bismuth. Foetal dose <0.1 mGy.'
                        ),
                        detailed_protocol_html=_preg_html,
                        special_notes=(
                            'Pregnancy-specific low-dose CTPA. Reduce kVp to 100, use iterative '
                            'reconstruction, lung FOV only. Foetal dose <0.1 mGy per Litmanovich '
                            'et al., AJR 2009; 193(4): 1109-1112 (DOI: 10.2214/AJR.10.5385). '
                            'Iodinated contrast safe per ACR 2025.'
                        ),
                        indication_json=_json2.dumps([
                            'Suspected PE in pregnancy',
                            'Positive Wells score with non-diagnostic V/Q',
                            'VTE in pregnancy (NICE NG158)',
                            'Pregnancy with acute chest pain / dyspnoea requiring PE exclusion',
                        ]),
                        validation_json=_json2.dumps({
                            'requires_egfr': True,
                            'egfr_threshold': 30,
                            'pregnancy_check_required': True,
                            'allergy_check_required': True,
                            'guideline_source': ['NICE NG158', 'ACR 2025', 'Litmanovich AJR 2009'],
                        }),
                        origin='admin',
                        is_published=True,
                        is_verified=True,
                        is_emergency=True,
                        is_paediatric=False,
                    )
                    db.session.add(_preg_row)
                    db.session.commit()
                    logger.info('PR2 N1: added CT Pulmonary Angiography — Pregnancy protocol')
        except Exception as _n1_err:
            db.session.rollback()
            logger.warning('PR2 N1 pregnancy CTPA seed skipped: %s', _n1_err)

        # -- PR2 / N3: backfill AJR DOI citations on split-bolus urogram and CTPA --
        try:
            if _migrations_needed and 'imaging_protocol' in _table_names:
                from models import ImagingProtocol as _IP3
                _N3_DOI_MARKER = '10.2214/AJR'
                _n3_updated = 0
                # Bladder cancer split-bolus (AJR 2008 — Chow et al.)
                _bl = _IP3.query.filter_by(slug='ct-bladder-cancer').first()
                if _bl:
                    _sn = _bl.special_notes or ''
                    if _N3_DOI_MARKER not in _sn:
                        _bl.special_notes = (
                            _sn.rstrip()
                            + (' ' if _sn and not _sn.endswith(' ') else '')
                            + 'Reference: Chow LC et al., Split-bolus MDCT urography, '
                            + 'AJR 2008; 191(2): 314-322. DOI: 10.2214/AJR.07.2288.'
                        )
                        _n3_updated += 1
                # Standard CTPA (ID 9) — add pregnancy AJR DOI
                _ctpa = _IP3.query.filter_by(slug='ct-pulmonary-angiography').first()
                if _ctpa:
                    _sn = _ctpa.special_notes or ''
                    if _N3_DOI_MARKER not in _sn:
                        _ctpa.special_notes = (
                            _sn.rstrip()
                            + (' ' if _sn and not _sn.endswith(' ') else '')
                            + 'For pregnancy variant see CT Pulmonary Angiography — Pregnancy '
                            + '(low-dose, kVp 100, lung FOV; foetal dose <0.1 mGy per Litmanovich '
                            + 'et al., AJR 2009; 193(4): 1109-1112. DOI: 10.2214/AJR.10.5385).'
                        )
                        _n3_updated += 1
                if _n3_updated:
                    db.session.commit()
                    logger.info('PR2 N3: appended AJR DOI citations to %d protocols', _n3_updated)
        except Exception as _n3_err:
            db.session.rollback()
            logger.warning('PR2 N3 DOI backfill skipped: %s', _n3_err)

        # -- PR2 / I3: add RCR Major Trauma reporting templates --
        try:
            if _migrations_needed and 'radiology_template' in _table_names:
                from models import RadiologyTemplate as _RT
                _RCR_TRAUMA_SOURCE = (
                    'Structure aligned with the Royal College of Radiologists Major '
                    'Adult Trauma Guidance 2024. Verify against local trauma network '
                    'reporting proforma before use.'
                )
                _primary_text = (
                    "=== PRIMARY SURVEY — WHOLE-BODY CT TRAUMA REPORT ===\n"
                    "\n"
                    "CLINICAL INFORMATION: [mechanism, vital signs, GCS]\n"
                    "\n"
                    "TECHNIQUE: Whole-body CT from the vertex to the pubic symphysis "
                    "with intravenous contrast. Reconstructions in axial, coronal and "
                    "sagittal planes, bone and soft-tissue windows.\n"
                    "\n"
                    "=== LIFE-THREATENING FINDINGS (PRIMARY SURVEY) ===\n"
                    "\n"
                    "A. AIRWAY / CERVICAL SPINE ALIGNMENT:\n"
                    "   - Airway patency: [patent / obstructed / intubated]\n"
                    "   - C-spine alignment: [normal / malalignment at ___ ]\n"
                    "   - Unstable fracture: [none / ___ ]\n"
                    "\n"
                    "B. BREATHING / CHEST:\n"
                    "   - Pneumothorax: [none / small / large / tension — side]\n"
                    "   - Haemothorax: [none / volume / side]\n"
                    "   - Pulmonary contusion / laceration: [none / region]\n"
                    "   - Flail segment or multiple rib fractures: [none / ___ ]\n"
                    "   - Tracheobronchial injury: [none / suspected]\n"
                    "   - Diaphragmatic rupture: [none / suspected]\n"
                    "\n"
                    "C. CIRCULATION / VASCULAR:\n"
                    "   - Active arterial extravasation: [none / site]\n"
                    "   - Aortic injury (contour, flap, intramural haematoma): [none / ___ ]\n"
                    "   - Great-vessel injury: [none / ___ ]\n"
                    "   - Haemopericardium / cardiac injury: [none / ___ ]\n"
                    "   - Solid-organ injury with active bleeding (AAST grade): [none / ___ ]\n"
                    "   - Pelvic fracture with arterial bleed: [none / ___ ]\n"
                    "\n"
                    "D. DISABILITY / CNS:\n"
                    "   - Intracranial haemorrhage (EDH / SDH / SAH / contusion / IVH): [none / ___ ]\n"
                    "   - Mass effect / midline shift: [none / ___ mm]\n"
                    "   - Herniation: [none / ___ ]\n"
                    "   - Skull fracture: [none / vault / base]\n"
                    "   - Spinal cord injury / canal compromise: [none / level]\n"
                    "\n"
                    "E. EXPOSURE / OTHER MAJOR INJURY:\n"
                    "   - Pelvic ring disruption: [none / stable / unstable]\n"
                    "   - Solid-organ injury without active bleed: [none / organ + AAST grade]\n"
                    "   - Hollow-viscus injury (free gas/fluid, wall defect): [none / ___ ]\n"
                    "\n"
                    "=== IMMEDIATE CONCLUSION (for trauma team) ===\n"
                    "1. [Most life-threatening finding — requires immediate action]\n"
                    "2. [Second priority finding]\n"
                    "3. [Third priority finding]\n"
                    "\n"
                    "A SECONDARY SURVEY REPORT WILL FOLLOW.\n"
                )
                _secondary_text = (
                    "=== SECONDARY SURVEY — DETAILED WHOLE-BODY CT TRAUMA REPORT ===\n"
                    "\n"
                    "This report supplements the primary survey and provides a detailed, "
                    "systematic review of all body regions.\n"
                    "\n"
                    "CLINICAL INFORMATION: [mechanism, vital signs, GCS, primary-survey findings]\n"
                    "\n"
                    "TECHNIQUE: Whole-body CT from the vertex to the pubic symphysis "
                    "with intravenous contrast. Axial, coronal, sagittal reconstructions; "
                    "bone and soft-tissue windows; thin-section reformats of spine.\n"
                    "\n"
                    "=== HEAD ===\n"
                    "- Brain parenchyma: [normal / contusion / haemorrhage / oedema]\n"
                    "- Extra-axial spaces: [normal / EDH / SDH / SAH — location, volume]\n"
                    "- Ventricles / basal cisterns: [normal / effacement / IVH]\n"
                    "- Skull vault / base: [normal / fracture — location]\n"
                    "- Facial bones / orbits / sinuses: [normal / ___ ]\n"
                    "- Temporal bones: [normal / fracture / ossicular injury]\n"
                    "\n"
                    "=== NECK / CERVICAL SPINE ===\n"
                    "- C-spine alignment and vertebral integrity C1–T1\n"
                    "- Pre-vertebral soft tissue swelling\n"
                    "- Larynx / hyoid / thyroid cartilage\n"
                    "- Airway patency and position of ETT if intubated\n"
                    "- Vascular (carotid/vertebral — if CTA performed)\n"
                    "\n"
                    "=== CHEST ===\n"
                    "- Lungs: contusion, laceration, aspiration\n"
                    "- Pleural spaces: pneumothorax, haemothorax (volume, side)\n"
                    "- Mediastinum: haematoma, aortic contour, pneumomediastinum\n"
                    "- Heart / pericardium: haemopericardium, cardiac silhouette\n"
                    "- Tracheobronchial tree\n"
                    "- Diaphragm: contour, herniation\n"
                    "- Ribs / sternum / clavicles / scapulae: fractures, flail segment\n"
                    "- Thoracic spine: alignment, vertebral integrity\n"
                    "\n"
                    "=== ABDOMEN ===\n"
                    "- Liver (AAST grade): [___]\n"
                    "- Spleen (AAST grade): [___]\n"
                    "- Pancreas (AAST grade, ductal integrity): [___]\n"
                    "- Kidneys (AAST grade, collecting system, vascular pedicle): [___]\n"
                    "- Adrenal glands\n"
                    "- Hollow viscera: free gas, free fluid, wall thickening/defect, "
                    "mesenteric stranding or haematoma\n"
                    "- Retroperitoneum: haemorrhage, gas\n"
                    "- Vessels: aorta, IVC, mesenteric\n"
                    "\n"
                    "=== PELVIS ===\n"
                    "- Pelvic ring (Young-Burgess / Tile classification)\n"
                    "- Acetabula, femoral heads\n"
                    "- Bladder (contusion, rupture — intraperitoneal/extraperitoneal)\n"
                    "- Urethra (if CT cystogram performed)\n"
                    "- Rectum, sigmoid\n"
                    "- Active extravasation and volume of pelvic haematoma\n"
                    "\n"
                    "=== SPINE (thoracolumbar) ===\n"
                    "- Vertebral body integrity T1–L5 and sacrum\n"
                    "- AO / TLICS classification of any fracture\n"
                    "- Canal compromise, retropulsion\n"
                    "- Paraspinal haematoma\n"
                    "\n"
                    "=== EXTREMITIES (as covered) ===\n"
                    "- Long bones and joints in the scan volume\n"
                    "- Vascular injury (CTA if performed)\n"
                    "\n"
                    "=== TUBES, LINES, DEVICES ===\n"
                    "- ETT, NG tube, ICDs, central lines, IABP, ECMO cannulae — position\n"
                    "\n"
                    "=== INCIDENTAL FINDINGS ===\n"
                    "[List any non-trauma findings for follow-up.]\n"
                    "\n"
                    "=== IMPRESSION ===\n"
                    "1. [Major finding + AAST grade / classification]\n"
                    "2. [Second finding]\n"
                    "3. [Third finding]\n"
                    "4. [Incidental findings requiring follow-up]\n"
                )
                _trauma_tpls = [
                    {
                        'slug': 'rcr-trauma-primary-survey-wbct',
                        'title': 'RCR Primary Survey Trauma Report (WBCT)',
                        'category': 'trauma',
                        'body_section': 'Multisystem',
                        'description': (
                            'Structured primary-survey report template for whole-body CT in '
                            'major adult trauma, following the RCR Major Adult Trauma Guidance '
                            '2024 framework. Emphasises life-threatening findings for immediate '
                            'communication to the trauma team.'
                        ),
                        'keywords': (
                            'trauma, wbct, whole body ct, polytrauma, primary survey, '
                            'rcr, major trauma, ATLS, TARN, resuscitation'
                        ),
                        'template_text': _primary_text,
                    },
                    {
                        'slug': 'rcr-trauma-secondary-survey-wbct',
                        'title': 'RCR Secondary Survey Trauma Report (WBCT)',
                        'category': 'trauma',
                        'body_section': 'Multisystem',
                        'description': (
                            'Detailed secondary-survey report template for whole-body CT in '
                            'major adult trauma, following the RCR Major Adult Trauma Guidance '
                            '2024 framework. Systematic head-to-toe assessment of all body '
                            'regions with AAST grading prompts.'
                        ),
                        'keywords': (
                            'trauma, wbct, whole body ct, polytrauma, secondary survey, '
                            'rcr, major trauma, AAST, staging, systematic'
                        ),
                        'template_text': _secondary_text,
                    },
                ]
                _tpl_added = 0
                for _spec in _trauma_tpls:
                    if _RT.query.filter_by(slug=_spec['slug']).first():
                        continue
                    _row = _RT(
                        slug=_spec['slug'],
                        title=_spec['title'],
                        origin='admin',
                        category=_spec['category'],
                        body_section=_spec['body_section'],
                        description=_spec['description'],
                        keywords=_spec['keywords'],
                        template_text=_spec['template_text'],
                        content_format='plain_text',
                        source_citation=_RCR_TRAUMA_SOURCE,
                        guideline_version='RCR Major Adult Trauma Guidance 2024',
                        is_available=True,
                        is_ai_generated=False,
                    )
                    db.session.add(_row)
                    _tpl_added += 1
                if _tpl_added:
                    db.session.commit()
                    logger.info('PR2 I3: added %d RCR trauma reporting templates', _tpl_added)
        except Exception as _i3_err:
            db.session.rollback()
            logger.warning('PR2 I3 trauma template seed skipped: %s', _i3_err)

        # -- PR4 / C1: scrub KOC positioning boilerplate + Aberdeen ARI references --
        # Idempotent: sentinel <!-- scrub:koc-ari-v1 --> marks rows that were
        # processed. Two targets:
        #   1. KOC-style positioning phrase: "Use the image on the right as a guide."
        #      — blanked out on all affected rows.
        #   2. Any "Aberdeen ARI" / "Aberdeen Royal Infirmary" mentions — replaced
        #      with a single space (user requested blank replacement).
        # The sentinel is appended once so subsequent deploys skip the row.
        try:
            if _migrations_needed and 'imaging_protocol' in _table_names:
                from models import ImagingProtocol as _IPScrub
                _SCRUB_SENTINEL = "<!-- scrub:koc-ari-v1 -->"
                _KOC_PHRASE_RE = _re.compile(
                    r"Use the image on the right as a guide\.?",
                    _re.IGNORECASE,
                )
                # Match "Aberdeen ARI", "Aberdeen Royal Infirmary", and "ARI Aberdeen"
                _ARI_RE = _re.compile(
                    r"\b(Aberdeen\s+Royal\s+Infirmary|Aberdeen\s+ARI|ARI\s+Aberdeen|Aberdeen\s*\(ARI\))\b",
                    _re.IGNORECASE,
                )
                # Text columns to scrub on ImagingProtocol
                _SCRUB_COLS = (
                    'title', 'shorthand_text', 'positioning',
                    'detailed_protocol_html', 'special_notes',
                    'keywords', 'indication_json',
                )
                _scrub_updated = 0
                for _row in _IPScrub.query.all():
                    _had_sentinel = False
                    # Check existing HTML for the sentinel — if present, skip
                    _existing_html = getattr(_row, 'detailed_protocol_html', '') or ''
                    if _SCRUB_SENTINEL in _existing_html:
                        continue
                    _changed = False
                    for _col in _SCRUB_COLS:
                        if not hasattr(_row, _col):
                            continue
                        _val = getattr(_row, _col, None)
                        if not _val or not isinstance(_val, str):
                            continue
                        _new = _KOC_PHRASE_RE.sub(' ', _val)
                        _new = _ARI_RE.sub(' ', _new)
                        # Collapse stray double spaces introduced by substitutions
                        _new = _re.sub(r'[ \t]{2,}', ' ', _new)
                        if _new != _val:
                            setattr(_row, _col, _new)
                            _changed = True
                    if _changed:
                        # Append sentinel once so we don't re-process
                        _row.detailed_protocol_html = (
                            (getattr(_row, 'detailed_protocol_html', '') or '') + _SCRUB_SENTINEL
                        )
                        _scrub_updated += 1
                if _scrub_updated:
                    db.session.commit()
                    logger.info('PR4 C1: scrubbed KOC/Aberdeen ARI references on %d imaging protocols', _scrub_updated)
        except Exception as _scrub_err:
            db.session.rollback()
            logger.warning('PR4 C1 scrub skipped: %s', _scrub_err)

        # -- PR4 / C2: remove old KOC paediatric CT protocols from ImagingProtocol --
        # Restricted to CT modality AND title starting with 'CT Paediatric' so
        # that legitimate MRI paediatric protocols (e.g. 'Paediatric Brain' in
        # the master JSON) survive.
        try:
            if _migrations_needed and 'imaging_protocol' in _table_names:
                from models import ImagingProtocol as _IPPaed
                _paed_rows = _IPPaed.query.filter(
                    _IPPaed.modality.ilike('CT'),
                    db.or_(
                        _IPPaed.title.ilike('CT Paediatric%'),
                        _IPPaed.title.ilike('CT Pediatric%'),
                    )
                ).all()
                if _paed_rows:
                    _paed_count = len(_paed_rows)
                    for _pr in _paed_rows:
                        db.session.delete(_pr)
                    db.session.commit()
                    logger.info('PR4 C2: removed %d paediatric CT protocols', _paed_count)
        except Exception as _paed_err:
            db.session.rollback()
            logger.warning('PR4 C2 paediatric removal skipped: %s', _paed_err)

        # -- PR4 / C3: master protocol sync REMOVED (protocol library removed) --

        # -- PR4 / C4: create MDT Suite tables (mdt_meeting + mdt_case) --
        # See docs/plans/MDT_SUITE_PLAN.md
        # Idempotent — uses checkfirst=True so re-runs are no-ops.
        try:
            from models import MdtMeeting as _MM, MdtCase as _MC
            if 'mdt_meeting' not in _table_names:
                _MM.__table__.create(db.engine, checkfirst=True)
                logger.info('PR4 C4: created mdt_meeting table')
            if 'mdt_case' not in _table_names:
                _MC.__table__.create(db.engine, checkfirst=True)
                logger.info('PR4 C4: created mdt_case table')
            # PostgreSQL pg_trgm index for fuzzy diagnosis search
            if db.engine.dialect.name == 'postgresql':
                try:
                    with db.engine.connect() as conn:
                        conn.execute(text(
                            'CREATE EXTENSION IF NOT EXISTS pg_trgm'
                        ))
                        conn.execute(text(
                            'CREATE INDEX IF NOT EXISTS ix_mdt_case_diagnosis_trgm '
                            'ON mdt_case USING gin (diagnosis gin_trgm_ops)'
                        ))
                        conn.commit()
                except Exception as _trgm_err:
                    logger.warning('PR4 C4 pg_trgm index skipped: %s', _trgm_err)
        except Exception as _mdt_err:
            db.session.rollback()
            logger.warning('PR4 C4 MDT table creation skipped: %s', _mdt_err)

        # ── Editable Admin Documents + Claude Memory Sync tables ──
        try:
            from models import AdminDocument as _AD, ClaudeMemoryUpdate as _CMU
            if 'admin_document' not in _table_names:
                _AD.__table__.create(db.engine, checkfirst=True)
                logger.info('Created admin_document table')
            if 'claude_memory_update' not in _table_names:
                _CMU.__table__.create(db.engine, checkfirst=True)
                logger.info('Created claude_memory_update table')
            from models import TourCapture as _TC
            if 'tour_capture' not in _table_names:
                _TC.__table__.create(db.engine, checkfirst=True)
                logger.info('Created tour_capture table')
            from models import ManualVerification as _MV
            if 'manual_verification' not in _table_names:
                _MV.__table__.create(db.engine, checkfirst=True)
                logger.info('Created manual_verification table')

            # Add new columns to peer_review_flag if missing
            if 'peer_review_flag' in _table_names:
                _prf_cols = {c['name'] for c in insp.get_columns('peer_review_flag')}
                _new_prf = {
                    'selected_text': 'TEXT',
                    'error_type': 'VARCHAR(50)',
                    'severity': 'VARCHAR(10)',
                    'page_url': 'VARCHAR(500)',
                }
                for _col, _type in _new_prf.items():
                    if _col not in _prf_cols:
                        try:
                            db.session.execute(text(f'ALTER TABLE peer_review_flag ADD COLUMN {_col} {_type}'))
                            logger.info('Added peer_review_flag.%s', _col)
                        except Exception:
                            pass
                db.session.commit()

            # Auto-sync markdown docs to DB on every deploy
            # Manifest: (slug, title, category, filepath)
            # .md files are converted from markdown; .html templates have Jinja stripped
            _DOC_MANIFEST = [
                ('business-finance-model', 'Business & Finance Model', 'finance', 'docs/BUSINESS_FINANCE_MODEL.md'),
                ('deployment-runbook', 'Deployment Runbook', 'technical', 'docs/DEPLOYMENT_RUNBOOK.md'),
                ('landing-page-tours', 'Landing Page Interactive Tours Plan', 'marketing', 'docs/plans/LANDING_PAGE_INTERACTIVE_TOURS_PLAN.md'),
                ('peer-review-v2', 'Peer Review v2 — Manual Verification + Global Flags', 'technical', 'docs/plans/PEER_REVIEW_V2_PLAN.md'),
                ('json-storage-refactor', 'JSON Storage Refactor — All AI Outputs', 'technical', 'docs/plans/JSON_STORAGE_REFACTOR_PLAN.md'),
                ('ai-documentation', 'AI Documentation', 'technical', 'templates/admin_ai_documentation.html'),
                ('marketing', 'Marketing & Business Intelligence', 'marketing', 'templates/admin_marketing.html'),
                ('seo-audit', 'SEO Audit', 'seo', 'templates/admin_seo_audit.html'),
                ('content-interact-test', 'ContentInteract & My Study Notes — Test Plan', 'qa', 'docs/tests/content_interact_test.md'),
                ('cbct-smart-reporter', 'CBCT Smart Reporter — Dentoalveolar Module', 'technical', 'docs/CBCT_SMART_REPORTER.md'),
            ]
            # One-time cleanup: remove old duplicates + stale template docs for fresh re-extraction
            # Sentinel: only run if the sentinel doc doesn't exist yet
            if not _AD.query.filter_by(slug='_cleanup_v2_done').first():
                for _old_slug in ('marketing-launch-kit', 'seo-audit-report', 'ai-documentation-ref',
                                  'seo-audit', 'ai-documentation', 'marketing'):
                    _old_doc = _AD.query.filter_by(slug=_old_slug).first()
                    if _old_doc:
                        db.session.delete(_old_doc)
                        logger.info('Cleanup v2: removed %s for re-creation', _old_slug)
                db.session.add(_AD(slug='_cleanup_v2_done', title='Cleanup v2 sentinel', category='general', content_html=''))
                db.session.flush()
                logger.info('Cleanup v2 complete')
            import markdown as _md
            import re as _re
            _docs_created = 0
            for _slug, _title, _cat, _fpath in _DOC_MANIFEST:
                if not _AD.query.filter_by(slug=_slug).first():
                    _html = ''
                    try:
                        with open(os.path.join(os.path.dirname(__file__), _fpath), 'r') as _f:
                            _raw = _f.read()
                        if _fpath.endswith('.md'):
                            _html = _md.markdown(_raw, extensions=['tables', 'fenced_code', 'toc'])
                        elif _fpath.endswith('.html'):
                            # Extract content between {% block content %} and {% endblock %}
                            _m = _re.search(r'\{%\s*block\s+content\s*%\}(.*?)(?:\{%\s*endblock\s*%\})', _raw, _re.DOTALL)
                            _html = _m.group(1).strip() if _m else _raw
                    except FileNotFoundError:
                        _html = f'<p><em>Source file {_fpath} not found.</em></p>'
                    db.session.add(_AD(slug=_slug, title=_title, category=_cat, content_html=_html))
                    _docs_created += 1
            # Remove sentinel from visible docs
            _sentinel = _AD.query.filter_by(slug='_cleanup_v2_done').first()
            if _sentinel:
                _sentinel.category = '_system'  # hidden from hub query
            # One-time DB content patches (Option B: DB is source of truth)
            _ai_doc = _AD.query.filter_by(slug='ai-documentation').first()
            if _ai_doc and 'Groq Whisper' in (_ai_doc.content_html or ''):
                import re as _re2
                _ai_doc.content_html = _re2.sub(
                    r'<tr>\s*<td><strong>Voice Transcription</strong></td>.*?</tr>',
                    '', _ai_doc.content_html, flags=_re2.DOTALL)
                logger.info('Patched ai-documentation: removed Groq Whisper')

            # Re-sync landing-page-tours from updated markdown
            _tours_doc = _AD.query.filter_by(slug='landing-page-tours').first()
            if _tours_doc and 'Data Capture Strategy' not in (_tours_doc.content_html or ''):
                try:
                    with open(os.path.join(os.path.dirname(__file__), 'docs/plans/LANDING_PAGE_INTERACTIVE_TOURS_PLAN.md'), 'r') as _f:
                        _tours_doc.content_html = _md.markdown(_f.read(), extensions=['tables', 'fenced_code', 'toc'])
                    logger.info('Re-synced landing-page-tours from updated markdown')
                except FileNotFoundError:
                    pass

            # -- CMV (Cross-Model Verification) doc patches (Apr 2026) --
            # Patch marketing doc: add CMV feature
            _mkt_doc = _AD.query.filter_by(slug='marketing').first()
            if _mkt_doc and 'Cross-Model Verification' not in (_mkt_doc.content_html or ''):
                _cmv_mkt_block = """
<h3>Cross-Model Verification (CMV) — Key Differentiator</h3>
<p><strong>RadInsights is the first radiology platform to implement Cross-Model Verification.</strong>
Every AI-generated statistical claim, measurement, prevalence rate, dose value, and guideline reference
is automatically sent to an independent AI model (Gemini) for fact-checking. This is the industry-standard
"LLM-as-Judge" approach used in enterprise AI safety — now applied to clinical content.</p>
<ul>
<li><strong>5-state badge system:</strong> Agreed (green), Disputed (red), Uncertain (amber), Admin Verified (blue), Dismissed</li>
<li><strong>Context-aware:</strong> Verification considers body section, imaging modality, and patient population</li>
<li><strong>Tolerance logic:</strong> Measurements within 15% = acceptable variation; staging criteria = strict matching</li>
<li><strong>Admin dashboard:</strong> Full claim review, manual reference attachment, bulk retroactive processing</li>
<li><strong>Transparent to users:</strong> Every content piece shows a trust badge with "How this works" explanation</li>
</ul>
<p><strong>Marketing angle:</strong> "Every claim independently fact-checked" — no other radiology AI tool does this.
Position as: trust, transparency, clinical safety. Target messaging: "We don't ask you to trust AI blindly."</p>
"""
                _mkt_doc.content_html = (_mkt_doc.content_html or '') + _cmv_mkt_block
                logger.info('Patched marketing doc: added CMV section')

            # Patch SEO doc: add CMV SEO strategy
            _seo_doc = _AD.query.filter_by(slug='seo-audit').first()
            if _seo_doc and 'Cross-Model Verification' not in (_seo_doc.content_html or ''):
                _cmv_seo_block = """
<h3>Cross-Model Verification — SEO Capitalisation</h3>
<p><strong>Target keywords:</strong> cross-model verification radiology, AI fact-checking medical, verified AI radiology,
independent AI verification, radiology AI accuracy, LLM-as-judge medical, AI claim verification</p>
<ul>
<li><strong>Trust page updated:</strong> /trust now describes 5-step verification pipeline with CMV as step 2</li>
<li><strong>Meta descriptions updated:</strong> Landing page, trust page, and OG tags now mention CMV</li>
<li><strong>Schema.org featureList:</strong> Added "Cross-Model Verification of AI claims" to WebApplication schema</li>
<li><strong>Content-level trust badges:</strong> Every AI output shows "Cross-Model Verified" badge — Google indexes this as trust signal</li>
<li><strong>Unique positioning:</strong> No competitor in radiology AI space has this feature — excellent for "AI safety in radiology" queries</li>
</ul>
<p><strong>Recommended actions:</strong></p>
<ol>
<li>Create a dedicated /cross-model-verification page explaining the technology (long-tail SEO)</li>
<li>Add CMV to the /about page and footer trust signals</li>
<li>Submit updated sitemap to GSC after deploy</li>
<li>Blog post: "Why we built Cross-Model Verification for radiology AI" (target: medical AI safety audience)</li>
</ol>
"""
                _seo_doc.content_html = (_seo_doc.content_html or '') + _cmv_seo_block
                logger.info('Patched seo-audit doc: added CMV SEO strategy')

            # Patch AI documentation doc: add CMV technical details
            _ai_doc2 = _AD.query.filter_by(slug='ai-documentation').first()
            if _ai_doc2 and 'Cross-Model Verification' not in (_ai_doc2.content_html or ''):
                _cmv_ai_block = """
<h3>Cross-Model Verification (CMV) — Technical</h3>
<table class="table table-sm">
<tr><td><strong>Verification Model</strong></td><td>Gemini 2.5 Flash (Google AI)</td></tr>
<tr><td><strong>API</strong></td><td>generativelanguage.googleapis.com/v1beta (free tier: 15 RPM, 1500 RPD)</td></tr>
<tr><td><strong>Module</strong></td><td>gemini_verify.py (standalone) + radinsight_peer_review.py (orchestrator)</td></tr>
<tr><td><strong>DB Model</strong></td><td>PeerReviewClaim — persists verdicts with admin override support</td></tr>
<tr><td><strong>Temperature</strong></td><td>0.1 (low for factual accuracy)</td></tr>
<tr><td><strong>Response Format</strong></td><td>application/json (structured claims array)</td></tr>
<tr><td><strong>Timeout</strong></td><td>30 seconds</td></tr>
<tr><td><strong>Cost</strong></td><td>$0 (free tier)</td></tr>
</table>
<p><strong>Claim types verified:</strong> measurement, epidemiology, criteria, dose, guideline, comparative</p>
<p><strong>Verdict states:</strong> agree, disagree, uncertain (+ admin overrides: verified, incorrect, dismissed)</p>
<p><strong>Integration points:</strong> anatomy, Smart Reporter, RadIQ, Vetting, SBA/Viva, pearls, algorithms (10 total)</p>
"""
                _ai_doc2.content_html = (_ai_doc2.content_html or '') + _cmv_ai_block
                logger.info('Patched ai-documentation doc: added CMV technical section')

            # Patch business model doc: add CMV as feature differentiator
            # Re-seed business-finance-model from updated markdown (Apr 15, 2026 pricing overhaul)
            _biz_doc = _AD.query.filter_by(slug='business-finance-model').first()
            if _biz_doc and '15 April 2026' not in (_biz_doc.content_html or ''):
                try:
                    import markdown
                    with open('docs/BUSINESS_FINANCE_MODEL.md', 'r') as _bf:
                        _biz_doc.content_html = markdown.markdown(_bf.read(), extensions=['tables', 'fenced_code'])
                    logger.info('Re-seeded business-finance-model doc from updated markdown')
                except Exception as _biz_err:
                    logger.warning('Failed to re-seed business doc: %s', _biz_err)

            # Update peer-review-v2 doc to reflect CMV replacing PubMed
            _pr_doc = _AD.query.filter_by(slug='peer-review-v2').first()
            if _pr_doc and 'Cross-Model Verification' not in (_pr_doc.content_html or ''):
                _cmv_pr_block = """
<h3>Cross-Model Verification (CMV) — Replaces PubMed Auto-Search (Apr 2026)</h3>
<p>The original PubMed-based auto-verification has been replaced with Gemini Cross-Model Verification.
PubMed regex matching was unreliable — most claims returned "unverified" because keyword search could not
match specific statistical claims to paper abstracts.</p>
<p><strong>New architecture:</strong></p>
<ol>
<li>AI generates content (Claude Opus/Sonnet)</li>
<li>Entire output sent to Gemini 2.5 Flash with context metadata (body section, modality, topic)</li>
<li>Gemini independently identifies and verifies ALL statistical claims</li>
<li>Results persisted in PeerReviewClaim DB table (5-state badge system)</li>
<li>Admin can override any verdict and attach manual PubMed/Radiopaedia references</li>
</ol>
<p>Manual verification (admin adding PubMed/Radiopaedia references) and user flag inaccuracy remain unchanged.</p>
"""
                _pr_doc.content_html = (_pr_doc.content_html or '') + _cmv_pr_block
                logger.info('Patched peer-review-v2 doc: added CMV update')

            # One-time fix (Jul 2026): TNM calculator count "72" was never accurate
            # (sitemap exposes 40) — align all docs to "40+" (more being added)
            for _slug in ('marketing', 'seo-audit'):
                _cnt_doc = _AD.query.filter_by(slug=_slug).first()
                if _cnt_doc and '72' in (_cnt_doc.content_html or ''):
                    _html = _cnt_doc.content_html
                    for _old, _new in (
                        ('72 TNM Calculators', '40+ TNM Calculators'),
                        ('72 TNM staging calculators', '40+ TNM staging calculators'),
                        ('72 TNM calculators', '40+ TNM calculators'),
                        ('72 calculators', '40+ calculators'),
                    ):
                        _html = _html.replace(_old, _new)
                    if _html != _cnt_doc.content_html:
                        _cnt_doc.content_html = _html
                        _docs_created += 1  # force commit below
                        logger.info('Patched %s doc: TNM calculator count 72 -> 40+', _slug)

            # One-time patch (Dec 2026): AI documentation — CBCT module section +
            # CMV facts that changed (Gemini 2.5 Flash retired; paid tier; key in header).
            _ai_doc3 = _AD.query.filter_by(slug='ai-documentation').first()
            if _ai_doc3 and 'CBCT Smart Reporter (Dentoalveolar)' not in (_ai_doc3.content_html or ''):
                _html = _ai_doc3.content_html or ''
                for _old, _new in (
                    ('Gemini 2.5 Flash (Google AI)',
                     'Gemini 3.5 Flash-Lite (Google AI; fallback 2.5 Flash-Lite; env GEMINI_CMV_MODELS)'),
                    ('generativelanguage.googleapis.com/v1beta (free tier: 15 RPM, 1500 RPD)',
                     'generativelanguage.googleapis.com/v1beta (paid prepay tier; key sent in x-goog-api-key header; HTTP 402 = credits exhausted)'),
                    ('<td>$0 (free tier)</td>', '<td>Paid tier — fractions of a cent per check</td>'),
                ):
                    _html = _html.replace(_old, _new)
                _html += """
<h3>CBCT Smart Reporter (Dentoalveolar)</h3>
<table class="table table-sm">
<tr><td><strong>Prompts</strong></td><td>CBCT_ASSIST_SYSTEM_PROMPT / CBCT_ASSIST_PROMPT (ai_smart_reporter.py); per-case frameworks from cbct_frameworks.py</td></tr>
<tr><td><strong>Models</strong></td><td>Opus 4.6 finalize (system prompt prompt-cached), Sonnet 4.6 follow-ups, Haiku 4.5 proofread (CBCT addendum)</td></tr>
<tr><td><strong>Error net</strong></td><td>AI claim-by-claim pass + deterministic validator (cbct_validator.py) + Gemini second read (cbct_second_read.py, gemini-3.8-flash, ~$0.006/report)</td></tr>
<tr><td><strong>Endpoints</strong></td><td>/api/smart-reporter/ai-assist (is_cbct), /api/smart-reporter/cbct-second-read (background), quick-review / generate-tree / transcribe (CBCT-aware)</td></tr>
<tr><td><strong>Output</strong></td><td>Lean 'review' block: must_check, surgeon_checklist, differentials, teaching_point (-41% output tokens)</td></tr>
<tr><td><strong>Tests</strong></td><td>tests/test_cbct_*.py (61 unit); live regression opt-in RUN_LIVE_CBCT=1</td></tr>
</table>
<p>Full details: Docs Hub &rarr; <em>CBCT Smart Reporter — Dentoalveolar Module</em>.</p>
"""
                _ai_doc3.content_html = _html
                _docs_created += 1  # force commit below
                logger.info('Patched ai-documentation doc: CBCT section + CMV facts (Dec 2026)')

            # One-time patch (10 Dec 2026, evening): CBCT real-case fixes. Appends,
            # never overwrites, so admin edits made in the browser are kept.
            _cbct_doc = _AD.query.filter_by(slug='cbct-smart-reporter').first()
            if _cbct_doc and 'Fix with AI' not in (_cbct_doc.content_html or ''):
                _cbct_doc.content_html = (_cbct_doc.content_html or '') + """
<h2>Update: real-case fixes (10 December 2026, evening)</h2>
<ul>
<li><strong>Correct, never delete.</strong> A wrongly worded observation (e.g. a nerve described as seen) is re-worded, never removed, and its surgical risk stays in the Comment.</li>
<li><strong>8th error class: modality visibility.</strong> Soft tissue (nerves, vessels) is not seen on CBCT; the claim is re-expressed as the bony correlate. A named-but-invisible structure gets identity options of corticated structures (mylohyoid groove or bridged canal, accessory mandibular canal, nutrient canal, or 'no distinct structure').</li>
<li><strong>Contradictions:</strong> only when both statements cannot be true of the same tissue at the same site (lamina dura loss with no root resorption is not a contradiction); descriptors per root are tested pairwise.</li>
<li><strong>Comment risk wording:</strong> one hedged phrase per risk category, including root form (curvature, dilaceration, hooked/comma apex: surgical difficulty, root fracture, retained apex). Curvature is described, never graded by an unmeasured angle.</li>
<li><strong>Precedence:</strong> removing advice to the clinician keeps the risk inside it; a referral question the draft does not answer is always a chip, never a stated (positive or negative) finding; clinical-only properties (patency, vitality, mobility) are flagged.</li>
<li><strong>The report speaks only to the referrer:</strong> no em dashes (labels take a colon), no text addressed to the trainee, no instructions to clinicians.</li>
<li><strong>Validator additions:</strong> reviewer/clinician-directed sentences become a "Rewrite or remove" chip; negative findings absent from the draft become a "Not in your draft" chip.</li>
<li><strong>Surgeon's checklist:</strong> every not-stated item has a "How to assess" line; stated items fold away.</li>
<li><strong>Second read:</strong> flags persist until the next report (previously cleared when corrections were resolved); Gemini also checks for dropped observations and false contradictions.</li>
<li><strong>Fix with AI</strong> (cbct_repair.py, POST /api/smart-reporter/cbct-repair): Sonnet turns each second-read flag into a chip in the current text; applies only where the flagged text still exists; flags Claude disputes stay visible with its reason. About $0.01 per click, 30 per user per hour.</li>
<li><strong>Rejected:</strong> extended thinking on the Opus Finalize call (one call exceeded 240 s against the 300 s limit).</li>
<li><strong>Tests:</strong> 78 unit tests; live regression 10 synthetic cases.</li>
</ul>
"""
                _docs_created += 1  # force commit below
                logger.info('Patched cbct-smart-reporter doc: real-case fixes (10 Dec 2026)')
            _ai_doc4 = _AD.query.filter_by(slug='ai-documentation').first()
            if _ai_doc4 and 'cbct-repair' not in (_ai_doc4.content_html or ''):
                _ai_doc4.content_html = (_ai_doc4.content_html or '') + """
<h4>CBCT: Fix with AI (Dec 2026)</h4>
<table class="table table-sm">
<tr><td><strong>Endpoint</strong></td><td>/api/smart-reporter/cbct-repair (trainee-triggered button on second-read warnings)</td></tr>
<tr><td><strong>Model</strong></td><td>claude-sonnet-4-6 via call_claude; cost tracked as 'cbct_repair' (~$0.01 per click); 30/h/user; PII check</td></tr>
<tr><td><strong>Behaviour</strong></td><td>Gemini flags turned into chips in the current report text (cbct_repair.py); deterministic patch application; validator re-run</td></tr>
</table>
"""
                _docs_created += 1  # force commit below
                logger.info('Patched ai-documentation doc: CBCT Fix with AI (Dec 2026)')

            if _docs_created:
                db.session.commit()
                logger.info('Auto-synced %d admin documents from manifest', _docs_created)
        except Exception as _adoc_err:
            db.session.rollback()
            logger.warning('Admin document table creation skipped: %s', _adoc_err)

        # -- Migrate old protocol category slugs to new 12-category system --
        # Only run if old categories still exist (one-time migration)
        _OLD_TO_NEW_CATEGORY = {
            'emergency': 'acute_emergency',
            'contrast': 'contrast_safety',
            'safety': 'mri_safety',
            'dose': 'radiation_protection',
            'routine': 'diagnostic_algorithms',
            'scoring': 'diagnostic_algorithms',
            'grading': 'diagnostic_algorithms',
            'criteria': 'diagnostic_algorithms',
            'staging': 'diagnostic_algorithms',
            'pathway': 'acute_emergency',
            'anatomy': 'diagnostic_algorithms',
            'imaging_features': 'diagnostic_algorithms',
            'management_support': 'post_procedural',
        }
        if 'clinical_protocol' in _table_names:
            # Quick check: do any old categories still exist?
            _has_old_cats = False
            try:
                _old_count = db.session.execute(text(
                    "SELECT COUNT(*) FROM clinical_protocol WHERE category IN ('emergency','contrast','routine','scoring','grading','criteria','staging','pathway','anatomy','imaging_features','management_support','trauma','safety','dose')"
                )).scalar() or 0
                _has_old_cats = _old_count > 0
            except Exception:
                pass
            if _has_old_cats:
                for _old_cat, _new_cat in _OLD_TO_NEW_CATEGORY.items():
                    try:
                        with db.engine.connect() as conn:
                            conn.execute(text(
                                'UPDATE clinical_protocol SET category = :new_cat WHERE category = :old_cat'
                            ), {'old_cat': _old_cat, 'new_cat': _new_cat})
                            conn.commit()
                    except Exception:
                        pass

        # -- incidental_finding_calculator --
        _add_col_if_missing('incidental_finding_calculator', 'body_section', 'body_section VARCHAR(100)')
        _add_col_if_missing('incidental_finding_calculator', 'category', 'category VARCHAR(100)')
        _add_col_if_missing('incidental_finding_calculator', 'description', 'description VARCHAR(500)')
        _add_col_if_missing('incidental_finding_calculator', 'algorithm_html', 'algorithm_html TEXT')
        _add_col_if_missing('incidental_finding_calculator', 'guideline_url', 'guideline_url VARCHAR(1000)')
        _add_col_if_missing('incidental_finding_calculator', 'verified_by_user_id', 'verified_by_user_id INTEGER')
        _add_col_if_missing('incidental_finding_calculator', 'verified_at', 'verified_at TIMESTAMP')
        _add_col_if_missing('incidental_finding_calculator', 'created_by_user_id', 'created_by_user_id INTEGER')
        _add_col_if_missing('incidental_finding_calculator', 'last_edit_note', 'last_edit_note VARCHAR(500)')

        # Widen guideline_source from VARCHAR(300) to TEXT (now stores JSON with references)
        try:
            with db.engine.connect() as conn:
                conn.execute(text(
                    'ALTER TABLE incidental_finding_calculator '
                    'ALTER COLUMN guideline_source TYPE TEXT'
                ))
                conn.commit()
        except Exception:
            pass  # already TEXT or table doesn't exist

        # -- reporting_algorithm: modality --
        _add_col_if_missing('reporting_algorithm', 'modality', 'modality VARCHAR(200)')

        # -- user: AI rate limiting --
        _add_col_if_missing('user', 'ai_usage_date', 'ai_usage_date DATE')
        _add_col_if_missing('user', 'ai_usage_count', 'ai_usage_count INTEGER DEFAULT 0')

        # -- user: Subscription tier & monthly AI usage --
        _add_col_if_missing('user', 'subscription_tier', "subscription_tier VARCHAR(20) DEFAULT 'free'")
        _add_col_if_missing('user', 'trial_started_at', 'trial_started_at TIMESTAMP')
        _add_col_if_missing('user', 'sr_usage_month', 'sr_usage_month INTEGER DEFAULT 0')
        _add_col_if_missing('user', 'radiq_usage_month', 'radiq_usage_month INTEGER DEFAULT 0')
        _add_col_if_missing('user', 'usage_reset_date', 'usage_reset_date DATE')

        # -- Generic content columns for notes/highlights/forum (OSCE guide, etc.) --
        _add_col_if_missing('candidate_note', 'content_type', 'content_type VARCHAR(30)')
        _add_col_if_missing('candidate_note', 'content_key', 'content_key VARCHAR(100)')
        _add_col_if_missing('text_highlight', 'content_type', 'content_type VARCHAR(30)')
        _add_col_if_missing('text_highlight', 'content_key', 'content_key VARCHAR(100)')
        _add_col_if_missing('forum_message', 'content_type', 'content_type VARCHAR(30)')
        _add_col_if_missing('forum_message', 'content_key', 'content_key VARCHAR(100)')

        # -- osce_case_image: annotation pairing --
        _add_col_if_missing('osce_case_image', 'is_annotated', 'is_annotated BOOLEAN DEFAULT false')
        _add_col_if_missing('osce_case_image', 'paired_image_id', 'paired_image_id INTEGER')
        # -- osce_case: multi-case linking --
        _add_col_if_missing('osce_case', 'linked_case_ids', 'linked_case_ids TEXT')

        # -- user: Login rate limiting (brute force protection) --
        _add_col_if_missing('user', 'failed_login_count', 'failed_login_count INTEGER DEFAULT 0')
        _add_col_if_missing('user', 'failed_login_last', 'failed_login_last TIMESTAMP')
        _add_col_if_missing('user', 'locked_until', 'locked_until TIMESTAMP')

        # -- user: TOTP 2FA --
        _add_col_if_missing('user', 'totp_secret', 'totp_secret TEXT')
        _add_col_if_missing('user', 'totp_enabled', 'totp_enabled BOOLEAN DEFAULT false NOT NULL')
        _add_col_if_missing('user', 'totp_backup_codes', 'totp_backup_codes TEXT')

        # -- user: Google OAuth --
        _add_col_if_missing('user', 'google_id', 'google_id VARCHAR(255)')

        # -- user: Stripe --
        _add_col_if_missing('user', 'stripe_customer_id', 'stripe_customer_id VARCHAR(255)')

        # -- user: Pending plan change (scheduled downgrades) --
        _add_col_if_missing('user', 'pending_subscription_tier', 'pending_subscription_tier VARCHAR(20)')
        _add_col_if_missing('user', 'pending_change_effective_date', 'pending_change_effective_date TIMESTAMP')

        # -- user: Onboarding tour --
        _add_col_if_missing('user', 'has_seen_tour', 'has_seen_tour BOOLEAN DEFAULT false NOT NULL')

        # -- learning_question: FRCR module --
        _add_col_if_missing('learning_question', 'module', 'module VARCHAR(100)')
        _add_col_if_missing('learning_question', 'tags', 'tags TEXT')
        _add_col_if_missing('learning_question', 'search_tags', 'search_tags TEXT')
        _add_col_if_missing('learning_question', 'description', 'description TEXT')

        # -- user: Widen token columns VARCHAR(255) → TEXT for encrypted storage --
        for _token_col in ['notion_access_token', 'anki_api_key']:
            _widen_col_to_text('user', _token_col)

        # -- reporting_session (legacy) --
        _add_col_if_missing('reporting_session', 'ask_claude_count', 'ask_claude_count INTEGER DEFAULT 0')
        _add_col_if_missing('reporting_session', 'updated_at', 'updated_at TIMESTAMP')

        # -- published_report (legacy) --
        _add_col_if_missing('published_report', 'algorithm_tree_json', 'algorithm_tree_json TEXT')

        # -- pii_override_log: granular action tracking --
        _add_col_if_missing('pii_override_log', 'action', "action VARCHAR(20) DEFAULT 'override' NOT NULL")

        # -- user: 2FA grace period for admin accounts --
        _add_col_if_missing('user', 'totp_grace_period_until', 'totp_grace_period_until TIMESTAMP')

        # -- user: autotext entries for Smart Reporter text expansion --
        _add_col_if_missing('user', 'autotext_entries', 'autotext_entries TEXT')

        # -- peer_review_claim: corrected text for inline content editing --
        _add_col_if_missing('peer_review_claim', 'corrected_claim_text', 'corrected_claim_text TEXT')

        # -- user: top-up report credits --
        _add_col_if_missing('user', 'report_credits', 'report_credits INTEGER DEFAULT 0')

        # Auto-seed AJCC body sections and disease sites if not present
        _seed_ajcc_data_if_needed()

        # Ensure superadmin account exists
        _ensure_superadmin_exists()

        # -- Ensure contrast reaction card protocols (IDs 1 & 11) are
        #    present, published, and categorised. The DB rows just need
        #    to exist so the view route finds them. Idempotent.
        try:
            from models import ClinicalProtocol
            _crc_rows = [
                (1, 'Contrast Reaction Card — Adult',
                 'Adult contrast reaction management: premedication, acute reactions, extravasation, renal safety, special populations.'),
                (11, 'Contrast Reaction Card — Paediatric',
                 'Paediatric contrast reaction management with weight-based dose calculator.'),
            ]
            _crc_placeholder = (
                '<!-- CRC --><p>This protocol renders the shared Contrast Reaction Card '
                '(6 tabs: premedication, acute reactions, extravasation, renal/CI-AKI, '
                'special populations, paediatric calculator).</p>'
            )
            _crc_citation = 'ACR Manual on Contrast Media 2025; RCR iRefer 8th Ed; ESUR iGuide'
            _crc_keywords = 'contrast reaction, premedication, anaphylaxis, extravasation, iodinated contrast, gadolinium, ACR, eGFR, metformin'
            for _pid, _title, _summary in _crc_rows:
                p = db.session.get(ClinicalProtocol, _pid)
                if p is None:
                    p = ClinicalProtocol(
                        id=_pid,
                        title=_title,
                        category='contrast_safety',
                        content_html=_crc_placeholder,
                        keywords=_crc_keywords,
                        source_citation=_crc_citation,
                        is_published=True,
                    )
                    db.session.add(p)
                else:
                    p.title = _title
                    p.category = 'contrast_safety'
                    p.is_published = True
                    if not p.keywords:
                        p.keywords = _crc_keywords
                    if not p.source_citation:
                        p.source_citation = _crc_citation
                    if not p.content_html or '<!-- CRC -->' not in (p.content_html or ''):
                        p.content_html = _crc_placeholder
            db.session.commit()
        except Exception as _crc_err:
            db.session.rollback()
            logger.warning('Contrast reaction card protocol migration skipped: %s', _crc_err)

        # -- Delete obsolete contrast protocols replaced by Contrast Reaction Card --
        # These 4 protocols are superseded by the 6-tab CRC (IDs 1 & 11).
        try:
            from models import ClinicalProtocol as _CP
            _obsolete_titles = [
                '%premedication%',
                '%renal impairment%',
                '%metformin%iodinated%',
                '%thyroid%iodinated%',
            ]
            _del_ids = []
            for _pat in _obsolete_titles:
                _old = _CP.query.filter(
                    _CP.title.ilike(_pat),
                    _CP.id.notin_([1, 11]),  # never touch CRC rows
                ).all()
                for _p in _old:
                    _del_ids.append(_p.id)
                    db.session.delete(_p)
            if _del_ids:
                ContentIntelligence.query.filter(
                    ContentIntelligence.content_type == 'protocol',
                    ContentIntelligence.content_id.in_(_del_ids),
                ).delete(synchronize_session=False)
            db.session.commit()
        except Exception as _del_err:
            db.session.rollback()
            logger.warning('Obsolete contrast protocol cleanup skipped: %s', _del_err)

        # -- One-time seed: CBCT implant-planning teaching case (DRAFT, Dec 2026) --
        if 'case' in _table_names:
            _seed_cbct_implant_planning_case()

    except Exception as e:
        logger.error(f"Error initializing database: {e}")
        raise


        # -- AI audit log reset removed — use admin endpoint POST /api/admin/reset-ai-costs instead.
        #    Startup migrations are unreliable on serverless (Vercel).
        try:
            pass  # No-op — reset via admin API
        except Exception as _reset_err:
            db.session.rollback()
            logger.warning('AI audit log reset skipped: %s', _reset_err)

# ============================================================================
# SECURITY HELPERS
# ============================================================================

import bleach as _bleach

# HTML sanitization for admin/AI-generated clinical content
_SANITIZE_ALLOWED_TAGS = list(_bleach.ALLOWED_TAGS) + [
    'div', 'span', 'p', 'br', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'table', 'thead', 'tbody', 'tfoot', 'tr', 'th', 'td', 'caption', 'colgroup', 'col',
    'ul', 'ol', 'li', 'dl', 'dt', 'dd',
    'img', 'figure', 'figcaption',
    'input', 'select', 'option', 'optgroup', 'label', 'button', 'form', 'textarea', 'fieldset', 'legend',
    'details', 'summary', 'section', 'article', 'nav', 'header', 'footer', 'aside', 'main',
    'hr', 'pre', 'code', 'sup', 'sub', 'mark', 'small', 'del', 'ins',
    'abbr', 'cite', 'dfn', 'kbd', 'samp', 'var', 'time', 'data',
    'svg', 'path', 'circle', 'rect', 'line', 'polyline', 'polygon', 'g', 'text', 'use', 'defs',
]

_SANITIZE_ALLOWED_ATTRS = {
    '*': ['class', 'id', 'style', 'role', 'aria-label', 'aria-hidden', 'aria-expanded',
          'aria-controls', 'aria-selected', 'aria-describedby', 'title', 'tabindex',
          'data-value', 'data-stage', 'data-type', 'data-target', 'data-toggle',
          'data-dismiss', 'data-parent', 'data-slide', 'data-slide-to', 'data-bs-toggle',
          'data-bs-target', 'data-bs-dismiss', 'data-bs-parent', 'data-category',
          'data-field', 'data-index', 'data-key', 'data-node', 'data-step',
          'onclick', 'onchange', 'oninput', 'onsubmit'],
    'a': ['href', 'target', 'rel', 'download'],
    'img': ['src', 'alt', 'width', 'height', 'loading'],
    'input': ['type', 'name', 'value', 'checked', 'placeholder', 'disabled', 'readonly',
              'min', 'max', 'step', 'required', 'pattern', 'autocomplete'],
    'select': ['name', 'disabled', 'required', 'multiple'],
    'option': ['value', 'selected', 'disabled'],
    'textarea': ['name', 'rows', 'cols', 'placeholder', 'disabled', 'readonly'],
    'button': ['type', 'disabled', 'name', 'value'],
    'form': ['action', 'method'],
    'td': ['colspan', 'rowspan'],
    'th': ['colspan', 'rowspan', 'scope'],
    'col': ['span'],
    'colgroup': ['span'],
    'label': ['for'],
    'time': ['datetime'],
    'svg': ['viewBox', 'xmlns', 'width', 'height', 'fill', 'stroke'],
    'path': ['d', 'fill', 'stroke', 'stroke-width', 'stroke-linecap', 'stroke-linejoin'],
    'circle': ['cx', 'cy', 'r', 'fill', 'stroke'],
    'rect': ['x', 'y', 'width', 'height', 'rx', 'ry', 'fill', 'stroke'],
    'line': ['x1', 'y1', 'x2', 'y2', 'stroke', 'stroke-width'],
}


def sanitize_clinical_html(html_content):
    """Sanitize admin/AI-generated clinical HTML, stripping script tags and event handlers.
    Allows a wide range of tags needed for interactive calculators and decision trees."""
    if not html_content:
        return html_content
    return _bleach.clean(
        html_content,
        tags=_SANITIZE_ALLOWED_TAGS,
        attributes=_SANITIZE_ALLOWED_ATTRS,
        strip=True,
    )


# EXIF stripping — remove GPS/device metadata from uploaded images (GDPR)
def _strip_exif(file_stream):
    """Strip EXIF metadata from image file stream. Returns cleaned BytesIO or original if not applicable."""
    try:
        from PIL import Image
        import io as _io
        file_stream.seek(0)
        img = Image.open(file_stream)
        if img.format not in ('JPEG', 'PNG', 'WEBP'):
            file_stream.seek(0)
            return file_stream
        # Re-save without EXIF
        clean = _io.BytesIO()
        img.save(clean, format=img.format, exif=b'')
        clean.seek(0)
        return clean
    except Exception:
        # If Pillow not installed or image can't be processed, pass through
        file_stream.seek(0)
        return file_stream


# Image magic byte validation (defense-in-depth alongside extension check + Cloudinary)
_IMAGE_MAGIC_BYTES = {
    b'\xff\xd8\xff': 'image/jpeg',
    b'\x89PNG': 'image/png',
    b'GIF87a': 'image/gif',
    b'GIF89a': 'image/gif',
}


def _validate_image_magic(file_stream, allowed_types=None):
    """Check file header matches claimed image type. Returns detected MIME type or None."""
    if allowed_types is None:
        allowed_types = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
    header = file_stream.read(12)
    file_stream.seek(0)
    for magic, mime in _IMAGE_MAGIC_BYTES.items():
        if header.startswith(magic):
            return mime if mime in allowed_types else None
    # WebP: RIFF....WEBP
    if header[:4] == b'RIFF' and header[8:12] == b'WEBP':
        return 'image/webp' if 'image/webp' in allowed_types else None
    return None


def _validate_return_url(url, default='/dashboard'):
    """Validate that a return URL is a safe local path (no open redirect)."""
    if not url:
        return default
    from urllib.parse import urlparse
    parsed = urlparse(url)
    # Reject absolute URLs with a scheme or netloc (external redirect)
    if parsed.scheme or parsed.netloc:
        return default
    # Reject protocol-relative URLs (//evil.com)
    if url.startswith('//'):
        return default
    # Must start with /
    if not url.startswith('/'):
        return default
    return url


# Register blueprints
app.register_blueprint(auth_bp)
app.register_blueprint(backup_bp)
app.register_blueprint(admin_bp)  # Sprint 2: Admin user management
app.register_blueprint(enrichment_bp)  # Data migration: Import, enrich, promote cases
app.register_blueprint(notes_bp)  # Notion + Anki integration for student notes
app.register_blueprint(resources_bp)  # PubMed, TCIA, RadiologyAssistant resources
app.register_blueprint(reference_image_bp)  # Reference image curation (CC-licensed CT/MRI, anatomy, concept)
# Initialize AJCC TNM module and register its blueprints
init_ajcc_tnm(app)
app.register_blueprint(admin_tnm_bp)  # AJCC TNM staging system - admin routes
app.register_blueprint(tnm_bp)  # AJCC TNM staging system - public routes
app.register_blueprint(tnm_calc_bp)  # TNM Calculator - standalone clinical-grade calculator
init_case_dicom(app)
app.register_blueprint(get_case_dicom_bp())  # Case DICOM Viewer - OneDrive image stacks
app.register_blueprint(reporting_bp)  # Algorithm Finder + Non-oncologic reporting templates
app.register_blueprint(if_bp)  # Radiology Tools - guideline-based calculators (URL: /incidental-findings)

from public_routes import public_bp
from osce_admin_routes import osce_admin_bp
from content_interact_routes import content_bp
app.register_blueprint(public_bp)  # Public preview pages for SEO (case library, etc.)
app.register_blueprint(osce_admin_bp)  # OSCE guide admin CRUD
app.register_blueprint(content_bp)  # Generic notes/highlights/forum for any content

from my_notes_routes import my_notes_bp
app.register_blueprint(my_notes_bp)  # My Study Notes — unified notes dashboard

from radiq_routes import radiq_bp
app.register_blueprint(radiq_bp)  # RadIQ - consultant-level AI assistant

app.register_blueprint(protocol_bp)  # Clinical Protocols + On-Call Helper

from vetting_routes import vetting_bp
app.register_blueprint(vetting_bp)  # Vetting Tool - imaging request workflow

from mdt_routes import mdt_bp
app.register_blueprint(mdt_bp)  # MDT Suite - multi-disciplinary team workflow

from stripe_routes import stripe_bp
app.register_blueprint(stripe_bp)  # Stripe payment & subscription management

# Global PII guard — blocks patient-identifiable data in all POST/PUT JSON requests
from pii_guard import create_pii_middleware
create_pii_middleware(app)

# Rate limits for auth endpoints are applied inline in auth.py via check_rate_limit()

# Security headers — applied to every response
@app.after_request
def add_security_headers(response):
    """Add security headers to every response."""
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'  # Allow same-origin iframes (TNM calc embeds)
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'camera=(), microphone=(self), geolocation=()'
    if is_production:
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    # Content Security Policy — allow self, Cloudinary (images), CDN (Bootstrap, Font Awesome)
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://www.googletagmanager.com https://www.google-analytics.com; "
        "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://fonts.googleapis.com; "
        "img-src 'self' data: blob: https://res.cloudinary.com https://*.cloudinary.com https://upload.wikimedia.org https://*.wikimedia.org https://prod-images-static.radiopaedia.org; "
        "font-src 'self' https://cdnjs.cloudflare.com https://fonts.gstatic.com; "
        "connect-src 'self' https://cdn.jsdelivr.net https://cdnjs.cloudflare.com https://res.cloudinary.com https://*.cloudinary.com https://fonts.googleapis.com https://fonts.gstatic.com https://www.googletagmanager.com https://www.google-analytics.com https://*.google-analytics.com https://*.analytics.google.com https://www.google.com https://*.google.com https://api.elsevier.com; "
        "frame-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'"
    )
    return response


# ============================================================================
# BEFORE-REQUEST HOOKS — bot blocking, 2FA enforcement, session fingerprint
# ============================================================================

# Known aggressive bots that burn CPU — block before any processing
_BLOCKED_BOTS = (
    'AhrefsBot', 'SemrushBot', 'MJ12bot', 'DotBot', 'BLEXBot',
    'PetalBot', 'YandexBot', 'Bytespider', 'GPTBot', 'ClaudeBot',
    'CCBot', 'DataForSeoBot', 'Sogou', 'Baiduspider',
    'SentryUptimeBot',
)

@app.before_request
def block_aggressive_bots():
    """Return 403 for known aggressive bots — saves CPU on every blocked request."""
    ua = request.headers.get('User-Agent', '')
    if any(bot in ua for bot in _BLOCKED_BOTS):
        return 'Blocked', 403

@app.before_request
def enforce_admin_2fa():
    """Redirect admin users without 2FA to profile page (after grace period expires).
    Skipped in local development (no VERCEL env var)."""
    if app.testing:
        return  # Skip in test environment
    if not (os.getenv('VERCEL') or os.getenv('VERCEL_ENV')):
        return  # Skip 2FA enforcement locally
    from flask_login import current_user as _cu
    if not _cu.is_authenticated:
        return
    if _cu.role != UserRole.ADMIN:
        return
    if getattr(_cu, 'totp_enabled', False):
        return  # 2FA already enabled
    # Check grace period
    grace = getattr(_cu, 'totp_grace_period_until', None)
    if grace and grace > datetime.utcnow():
        return  # Still within grace period
    # Exempt certain endpoints so the user can actually set up 2FA
    exempt_prefixes = ('/auth/profile', '/auth/logout', '/static/', '/api/admin/2fa', '/auth/api/2fa')
    if request.path.startswith(tuple(exempt_prefixes)):
        return
    # For API requests return JSON, for page requests redirect
    if request.is_json or request.headers.get('Accept', '').startswith('application/json'):
        return jsonify({'error': 'Two-factor authentication is required for admin accounts. Please set it up in your profile.', 'redirect': '/auth/profile'}), 403
    flash('Two-factor authentication is required for admin accounts. Please set up 2FA below to continue.', 'warning')
    return redirect('/auth/profile')


@app.before_request
def validate_session_fingerprint():
    """Invalidate session if User-Agent changes (detect session hijacking)."""
    from flask_login import current_user as _cu
    import hashlib as _hashlib
    if not _cu.is_authenticated:
        return
    ua = request.headers.get('User-Agent', '')
    fp = _hashlib.sha256(ua.encode()).hexdigest()[:16]
    stored = session.get('_ua_fp')
    if stored is None:
        # Legacy session — stamp it now, don't invalidate
        session['_ua_fp'] = fp
        return
    if stored != fp:
        logger.warning(f"Session fingerprint mismatch for user {_cu.id} — logging out")
        from flask_login import logout_user
        logout_user()
        session.clear()
        if request.is_json or request.headers.get('Accept', '').startswith('application/json'):
            return jsonify({'error': 'Session invalidated due to security check. Please log in again.'}), 401
        return redirect('/auth/login')


# ============================================================================
# SEO CONTEXT PROCESSORS
# ============================================================================

@app.context_processor
def seo_helpers():
    """Provide SEO helper functions to all templates."""
    def canonical_url():
        return request.url.split('?')[0]  # Strip query params
    # Launch-price end date for "£14/month from <date>" labels (single source:
    # stripe_routes.POST_LAUNCH_DATE, which also decides what Checkout charges).
    try:
        from stripe_routes import POST_LAUNCH_DATE as _pld
        launch_end_label = f"{_pld.day} {_pld.strftime('%b %Y')}"
    except Exception:
        launch_end_label = 'launch'
    return {'canonical_url': canonical_url, 'launch_end_label': launch_end_label}


# ============================================================================
# CRON ENDPOINTS (Vercel Cron - 60s timeout even on Hobby plan)
# ============================================================================

@app.route('/api/cron/process-tnm-jobs', methods=['GET', 'POST'])
def process_tnm_generator_jobs():
    """
    Cron endpoint to process pending TNM generator jobs.
    Called by Vercel Cron every minute. Has 60s timeout (vs 10s for regular endpoints).

    Security: Vercel cron jobs include CRON_SECRET header.
    """
    import os
    from datetime import datetime
    from models import TNMGeneratorJob

    # Verify cron secret (Vercel sets this automatically)
    cron_secret = os.environ.get('CRON_SECRET')
    auth_header = request.headers.get('Authorization', '')

    if app.debug:
        # Allow in development without secret
        pass
    elif not cron_secret:
        # Production: CRON_SECRET must be configured
        logger.error("CRON_SECRET not configured — rejecting cron request")
        return jsonify({'error': 'Unauthorized'}), 401
    elif not auth_header.endswith(cron_secret):
        return jsonify({'error': 'Unauthorized'}), 401

    # Get oldest pending job
    job = TNMGeneratorJob.query.filter_by(status='pending').order_by(TNMGeneratorJob.created_at).first()

    if not job:
        return jsonify({'message': 'No pending jobs'}), 200

    try:
        # Mark as running
        job.status = 'running'
        job.started_at = datetime.utcnow()
        db.session.commit()

        logger.info(f"[TNM Cron] Processing job {job.job_id} for {job.slug}")

        # Generate the calculator
        from tnm_calculator.tnm_generator import generate_and_save_tnm_content
        import json

        special_features = []
        if job.special_features:
            try:
                special_features = json.loads(job.special_features)
            except:
                pass

        success, message, result_data = generate_and_save_tnm_content(
            db=db,
            slug=job.slug,
            cancer_name=job.cancer_name,
            body_section=job.body_section,
            staging_system=job.staging_system,
            special_features=special_features,
            description=job.description or '',
            special_notes=job.special_notes or '',
            user_id=job.created_by_user_id,
            overwrite=getattr(job, 'overwrite', False)  # Pass overwrite flag
        )

        # Track AI usage for TNM generation
        try:
            from ai_cost_tracker import track_ai_call
            track_ai_call(job.created_by_user_id or 0, 'generate_tnm',
                          model=result_data.get('model', '') if isinstance(result_data, dict) else '',
                          input_summary=f"tnm: {job.cancer_name}")
        except Exception:
            pass

        if success:
            job.status = 'completed'
            job.completed_at = datetime.utcnow()
            logger.info(f"[TNM Cron] Job {job.job_id} completed successfully")
        else:
            job.status = 'failed'
            job.error_message = message
            job.completed_at = datetime.utcnow()
            logger.error(f"[TNM Cron] Job {job.job_id} failed: {message}")

        db.session.commit()

        return jsonify({
            'job_id': job.job_id,
            'status': job.status,
            'message': message
        }), 200

    except Exception as e:
        logger.exception(f"[TNM Cron] Job {job.job_id} error: {e}")
        job.status = 'failed'
        job.error_message = str(e)
        job.completed_at = datetime.utcnow()
        db.session.commit()

        return jsonify({
            'job_id': job.job_id,
            'status': 'failed',
            'error': str(e)
        }), 500


@app.route('/api/cron/data-retention-cleanup', methods=['GET', 'POST'])
def data_retention_cleanup():
    """
    Cron endpoint for GDPR data retention cleanup.
    Deletes expired recovery codes, approval codes, and stale TNM jobs.
    """
    from datetime import datetime, timedelta
    from models import AccountRecoveryCode, AdminApprovalCode, TNMGeneratorJob, RateLimitEntry, User, ErasureLog

    # Verify cron secret
    cron_secret = os.environ.get('CRON_SECRET')
    auth_header = request.headers.get('Authorization', '')
    if app.debug:
        pass
    elif not cron_secret:
        logger.error("CRON_SECRET not configured — rejecting cron request")
        return jsonify({'error': 'Unauthorized'}), 401
    elif not auth_header.endswith(cron_secret):
        return jsonify({'error': 'Unauthorized'}), 401

    now = datetime.utcnow()
    cleaned = {}

    try:
        # 1. Expired recovery codes (older than 7 days past expiry)
        cutoff_recovery = now - timedelta(days=7)
        expired_recovery = AccountRecoveryCode.query.filter(
            AccountRecoveryCode.expires_at < cutoff_recovery
        ).delete(synchronize_session=False)
        cleaned['expired_recovery_codes'] = expired_recovery

        # 2. Expired/used approval codes (older than 30 days past expiry)
        cutoff_approval = now - timedelta(days=30)
        expired_approvals = AdminApprovalCode.query.filter(
            AdminApprovalCode.expires_at < cutoff_approval
        ).delete(synchronize_session=False)
        cleaned['expired_approval_codes'] = expired_approvals

        # 3. Completed/failed TNM generator jobs older than 90 days
        cutoff_jobs = now - timedelta(days=90)
        old_jobs = TNMGeneratorJob.query.filter(
            TNMGeneratorJob.status.in_(['completed', 'failed']),
            TNMGeneratorJob.completed_at < cutoff_jobs
        ).delete(synchronize_session=False)
        cleaned['old_tnm_jobs'] = old_jobs

        # 4. Rate limit entries older than 24 hours
        cutoff_rate = now - timedelta(hours=24)
        old_rate = RateLimitEntry.query.filter(
            RateLimitEntry.hit_at < cutoff_rate
        ).delete(synchronize_session=False)
        cleaned['old_rate_limit_entries'] = old_rate

        # 5. Auto-purge soft-deleted accounts older than 31 days (GDPR right to erasure)
        from access_control import delete_user_completely
        import hashlib
        cutoff_purge = now - timedelta(days=31)
        stale_users = User.query.filter(
            User.is_deleted == True,
            User.deleted_at < cutoff_purge
        ).all()
        purged_count = 0
        for stale_user in stale_users:
            email_hash = hashlib.sha256(stale_user.email.encode()).hexdigest()
            success, result = delete_user_completely(stale_user)
            if success:
                purged_count += 1
                db.session.add(ErasureLog(
                    erasure_type='auto_purge',
                    initiated_by_user_id=None,
                    target_user_email_hash=email_hash,
                    records_deleted=json.dumps(result) if isinstance(result, dict) else str(result)
                ))
                db.session.commit()
                logger.info(f"[Data Retention] Auto-purged soft-deleted user (hash: {email_hash[:12]}...)")
            else:
                logger.error(f"[Data Retention] Failed to purge user (hash: {email_hash[:12]}...): {result}")
        cleaned['auto_purged_users'] = purged_count

        db.session.commit()
        total = sum(cleaned.values())
        if total > 0:
            logger.info(f"[Data Retention] Cleaned {total} records: {cleaned}")
        return jsonify({'status': 'ok', 'cleaned': cleaned}), 200

    except Exception as e:
        db.session.rollback()
        logger.error(f"[Data Retention] Cleanup error: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/')
def index():
    """Smart dashboard - students see student dashboard, admins can access admin features"""
    # Temporary: log User-Agent to identify 60-second pinger
    _ua = request.headers.get('User-Agent', 'unknown')
    if not current_user.is_authenticated:
        logger.info('Landing page hit — UA: %s', _ua[:120])
    if current_user.is_authenticated:
        return redirect(url_for('dashboard'))
    return render_template('landing.html')


@app.route('/privacy')
@app.route('/privacy-policy')
def privacy_policy():
    """Privacy Policy page - required for Notion OAuth and GDPR compliance"""
    return render_template('privacy_policy.html')


@app.route('/terms')
@app.route('/terms-of-use')
def terms_of_use():
    """Terms of Use page - required for legal compliance"""
    return render_template('terms_of_use.html')


@app.route('/pricing')
def pricing():
    """Standalone pricing page — works for guests and authenticated users."""
    from datetime import timedelta
    user_data = None
    if current_user.is_authenticated:
        tier = getattr(current_user, 'subscription_tier', 'free') or 'free'
        trial_days_left = None
        trial_active = False
        if tier == 'free' and current_user.trial_started_at is not None:
            trial_end = current_user.trial_started_at + timedelta(days=7)
            remaining = (trial_end - datetime.utcnow()).days
            trial_days_left = max(0, remaining)
            trial_active = remaining >= 0
        trial_expired = (tier == 'free' and current_user.trial_started_at is not None and not trial_active)
        user_data = {
            'tier': tier,
            'trial_active': trial_active,
            'trial_expired': trial_expired,
            'trial_days_left': trial_days_left,
            'subscription_end_date': current_user.subscription_end_date.strftime('%d %b %Y') if current_user.subscription_end_date else None,
            'has_stripe_customer': bool(current_user.stripe_customer_id),
            'pending_tier': current_user.pending_subscription_tier,
            'pending_date': current_user.pending_change_effective_date.strftime('%d %b %Y') if current_user.pending_change_effective_date else None,
        }
    requested_plan = request.args.get('plan', '')
    return render_template('pricing.html', user_data=user_data, requested_plan=requested_plan)


@app.route('/trust')
@app.route('/trust-and-accuracy')
def trust_accuracy():
    """Trust & Accuracy page - peer-review process and data security measures"""
    return render_template('trust_accuracy.html')


@app.route('/about')
def about():
    """About page - app philosophy, design principles, and developer info"""
    return render_template('about.html')


@app.route('/essential-tnm-concepts')
def essential_tnm_concepts():
    """Essential TNM Concepts for Registrars - IARC guide embedded in iframe"""
    return render_template('essential_tnm_concepts.html')



@app.route('/cv')
def cv():
    """Curriculum Vitae page - black background, gold serif style"""
    return render_template('cv.html')


@app.route('/favicon.ico')
def favicon():
    """Redirect /favicon.ico to Cloudinary-hosted favicon for consistent browser tab icons."""
    return redirect('https://res.cloudinary.com/dx7b7chvn/image/upload/f_png,q_auto,w_32,h_32,c_fill/v1769503549/frcr-rev-logo-solid_wnltqf.png', code=301)


@app.route('/manifest.json')
def manifest():
    """Serve manifest.json with correct MIME type for PWA installation."""
    return send_from_directory('static', 'manifest.json', mimetype='application/manifest+json')


@app.route('/service-worker.js')
def service_worker():
    """Serve service-worker.js from root path for proper PWA scope."""
    response = send_from_directory('static', 'service-worker.js', mimetype='application/javascript')
    # Allow service worker to control pages at root scope
    response.headers['Service-Worker-Allowed'] = '/'
    return response


@app.route('/dashboard')
@login_required
def dashboard():
    """Main dashboard for students"""
    from models import CandidateNote, TextHighlight, Case
    
    # Get user statistics
    notes_count = CandidateNote.query.filter_by(user_id=current_user.id)\
        .filter(CandidateNote.content_type != '__migration_v1__').count()
    highlights_count = TextHighlight.query.filter_by(user_id=current_user.id).count()
    
    # Count of cases with notes (reviewed cases)
    reviewed_count = db.session.query(CandidateNote.case_id).filter_by(user_id=current_user.id).distinct().count()
    
    # Total public cases
    case_count = Case.query.filter_by(is_public=True).count()
    
    return render_template('student_dashboard.html',
                         notes_count=notes_count,
                         highlights_count=highlights_count,
                         reviewed_count=reviewed_count,
                         case_count=case_count)


@app.route('/api/tour/complete', methods=['POST'])
@login_required
def tour_complete():
    """Mark onboarding tour as seen for current user."""
    current_user.has_seen_tour = True
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/pii-override-log', methods=['POST'])
@login_required
def pii_override_log():
    """Log a PII guard action (override, dismiss, batch_dismiss) for audit trail."""
    data = request.get_json(silent=True) or {}
    action = data.get('action', 'override')
    if action not in ('override', 'dismiss', 'batch_dismiss'):
        action = 'override'
    try:
        log = PiiOverrideLog(
            user_id=current_user.id,
            action=action,
            flagged_types=', '.join(data.get('flagged_types', [])),
            flagged_count=data.get('flagged_count', 0),
            target_url=data.get('target_url', '')[:500]
        )
        db.session.add(log)
        db.session.commit()
        logger.info(f'PII {action} logged: user={current_user.id} types={log.flagged_types} url={log.target_url}')
    except Exception as e:
        logger.warning(f'Failed to log PII override: {e}')
    return jsonify({'success': True})


# ==================== SUGGEST A CASE: Student-powered case contribution ====================

@app.route('/suggest-case')
@login_required
def suggest_case():
    """Student-facing page for suggesting a new case."""
    return render_template('suggest_case.html')


def _normalize_diagnosis(text):
    """Normalize diagnosis text for similarity comparison: lowercase, strip laterality."""
    import re
    text = text.lower().strip()
    text = re.sub(r'^(right|left|bilateral|rt|lt|bilat)\s+', '', text)
    return text


def _find_similar_diagnoses(diagnosis_text, threshold=0.3, limit=5):
    """Find existing cases with similar diagnoses using pg_trgm similarity."""
    from sqlalchemy import text
    normalized = _normalize_diagnosis(diagnosis_text)
    if len(normalized) < 3:
        return []

    sql = text("""
        SELECT id, case_number, diagnosis, status,
               GREATEST(
                   similarity(lower(diagnosis), :normalized),
                   similarity(
                       regexp_replace(lower(diagnosis), '^(right|left|bilateral|rt|lt|bilat)\\s+', ''),
                       :normalized
                   )
               ) AS sim
        FROM "case"
        WHERE GREATEST(
                  similarity(lower(diagnosis), :normalized),
                  similarity(
                      regexp_replace(lower(diagnosis), '^(right|left|bilateral|rt|lt|bilat)\\s+', ''),
                      :normalized
                  )
              ) > :threshold
        ORDER BY sim DESC
        LIMIT :lim
    """)
    rows = db.session.execute(sql, {
        'normalized': normalized,
        'threshold': threshold,
        'lim': limit
    }).fetchall()

    results = []
    for r in rows:
        # Raw SQL returns status as string (PostgreSQL enum value)
        status_str = r.status.value if hasattr(r.status, 'value') else str(r.status)
        results.append({
            'id': r.id,
            'case_number': r.case_number,
            'diagnosis': r.diagnosis,
            'status': status_str,
            'similarity': round(float(r.sim), 3)
        })
    return results


@app.route('/api/diagnoses/similar')
@login_required
def get_similar_diagnoses():
    """Find existing cases with similar diagnoses (pg_trgm fuzzy matching)."""
    q = (request.args.get('q') or '').strip()
    if len(q) < 3:
        return jsonify([])

    try:
        threshold = float(request.args.get('threshold', 0.3))
    except (ValueError, TypeError):
        threshold = 0.3

    threshold = max(0.1, min(threshold, 0.9))

    try:
        results = _find_similar_diagnoses(q, threshold=threshold)
        return jsonify(results)
    except Exception as e:
        # pg_trgm extension may not be enabled
        logger.error(f"Similar diagnoses query failed: {e}")
        return jsonify([])


@app.route('/api/suggest-case/create', methods=['POST'])
@login_required
def create_suggested_case():
    """Create a case as a student suggestion (always DRAFT status)."""
    from models import FRCRModule, BodyPart, AgeGroup, CaseStatus
    import re

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid request'}), 400

    diagnosis = (data.get('diagnosis') or '').strip()
    if not diagnosis:
        return jsonify({'error': 'Diagnosis is required'}), 400
    if not data.get('module'):
        return jsonify({'error': 'Module is required'}), 400
    if not data.get('body_part'):
        return jsonify({'error': 'Body Part is required'}), 400

    # Duplicate check (soft guard): warn if similar published/reviewed case exists
    if not data.get('confirmed'):
        try:
            similar = _find_similar_diagnoses(diagnosis, threshold=0.5)
            # Only flag published or pending_review cases
            flagged = [s for s in similar if s['status'] in ('published', 'pending_review')]
            if flagged:
                return jsonify({
                    'needs_confirmation': True,
                    'similar_cases': flagged
                })
        except Exception:
            pass  # Don't block creation if similarity check fails

    try:
        module_enum = FRCRModule[data['module']]
    except KeyError:
        return jsonify({'error': 'Invalid module'}), 400
    try:
        body_part_enum = BodyPart[data['body_part']]
    except KeyError:
        return jsonify({'error': 'Invalid body part'}), 400

    age_group_enum = None
    if data.get('age_group'):
        try:
            age_group_enum = AgeGroup[data['age_group']]
        except KeyError:
            pass

    # Rate limit: max 5 DRAFT cases per student
    draft_count = Case.query.filter_by(
        created_by_user_id=current_user.id,
        status=CaseStatus.DRAFT
    ).count()
    if draft_count >= 5:
        return jsonify({'error': 'You have 5 draft cases. Please submit or delete existing drafts before creating more.'}), 429

    # Auto-generate case_number
    short_code = data['body_part'].replace('_', '').upper()[:6]
    prefix = f"{short_code}-"
    existing = Case.query.filter(
        Case.body_part == body_part_enum,
        Case.case_number.ilike(f"{prefix}%")
    ).all()
    max_num = 0
    for c in existing:
        if c.case_number:
            match = re.search(r'-(\d+)$', c.case_number)
            if match:
                num = int(match.group(1))
                if num > max_num:
                    max_num = num
    case_number = f"{prefix}{max_num + 1:03d}"

    # Contributor name for attribution (falls back to user's full_name)
    contributor_name = (data.get('contributor_name') or '').strip() or current_user.full_name

    try:
        case = Case(
            case_number=case_number,
            diagnosis=diagnosis,
            module=module_enum,
            body_part=body_part_enum,
            age_group=age_group_enum,
            status=CaseStatus.DRAFT,
            is_public=False,
            created_by_user_id=current_user.id,
            contributor_name=contributor_name
        )
        db.session.add(case)
        db.session.commit()
        return jsonify({'success': True, 'case_id': case.id, 'case_number': case.case_number})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Failed to create case: {str(e)}'}), 500


@app.route('/api/case/<int:case_id>/contributor-notes', methods=['PUT'])
@login_required
def update_contributor_notes(case_id):
    """Save student Additional Insights for a case."""
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({'error': 'Unauthorized'}), 403

    data = request.get_json() or {}
    case.contributor_notes = (data.get('notes') or '').strip()
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/case/<int:case_id>/submit-for-review', methods=['POST'])
@login_required
def submit_case_for_review(case_id):
    """Submit a student-suggested case for admin review."""
    from models import CaseStatus, CaseApprovalQueue

    case = Case.query.get(case_id)
    if not case:
        return jsonify({'error': 'Case not found'}), 404
    if case.created_by_user_id != current_user.id:
        return jsonify({'error': 'Unauthorized'}), 403
    if case.status != CaseStatus.DRAFT:
        return jsonify({'error': 'Only draft cases can be submitted for review'}), 400

    case.status = CaseStatus.PENDING_REVIEW

    # Create approval queue entry (upsert — ignore if already exists)
    existing_entry = CaseApprovalQueue.query.filter_by(case_id=case.id).first()
    if not existing_entry:
        queue_entry = CaseApprovalQueue(
            case_id=case.id,
            submitted_by_user_id=current_user.id
        )
        db.session.add(queue_entry)

    db.session.commit()

    # Send email notification to admin (best effort)
    try:
        from auth import send_case_review_notification
        send_case_review_notification(case, current_user)
    except Exception as e:
        logger.warning(f"Email notification failed: {e}")

    return jsonify({'success': True, 'message': 'Case submitted for review. Thank you!'})


@app.route('/api/my-suggested-cases')
@login_required
def get_my_suggested_cases():
    """Get all cases created by the current user."""
    from models import CaseStatus
    cases = Case.query.filter_by(
        created_by_user_id=current_user.id
    ).order_by(Case.created_at.desc()).all()

    return jsonify([{
        'id': c.id,
        'diagnosis': c.diagnosis,
        'module': c.module.value if c.module else None,
        'status': c.status.value if c.status else 'draft',
        'created_at': c.created_at.isoformat() if c.created_at else None,
        'image_count': len(c.images) if c.images else 0,
    } for c in cases])


# ==================== STUDENT REVISION: BALANCED REVISION ====================
# This section implements the balanced revision feature for students
# CRITICAL: Does NOT interfere with examiner workflows

@app.route('/revision/start-balanced')
@login_required
def start_balanced_revision():
    """
    Start a new balanced revision session.
    Selects 6 random cases from each FRCR module (36 total cases).
    Prioritizes cases the user hasn't seen or has seen least recently.
    """
    from models import FRCRModule, Case, RevisionSession, RevisionHistory
    import json
    from sqlalchemy import func
    
    
    try:
        # Get all FRCR modules
        all_modules = list(FRCRModule)
        selected_case_ids = []
        
        # For each module, select 6 cases
        for module in all_modules:
            
            # Strategy: Get cases with LEFT JOIN to revision_history
            # Priority: unseen > least recently seen > random
            
            # Subquery: Get last_seen_at for each case for this user
            seen_subquery = db.session.query(
                RevisionHistory.case_id,
                func.max(RevisionHistory.last_seen_at).label('last_seen')
            ).filter(
                RevisionHistory.user_id == current_user.id
            ).group_by(RevisionHistory.case_id).subquery()
            
            # Main query: Get public cases for this module
            # LEFT JOIN with history to get seen status
            # Order by: NULL last_seen first (unseen), then oldest last_seen, then random
            cases = db.session.query(Case).filter(
                Case.is_public == True,
                Case.module == module
            ).outerjoin(
                seen_subquery,
                Case.id == seen_subquery.c.case_id
            ).order_by(
                seen_subquery.c.last_seen.asc().nullsfirst(),  # Unseen first
                func.random()  # Then random among same category
            ).limit(6).all()
            
            case_ids_for_module = [c.id for c in cases]
            selected_case_ids.extend(case_ids_for_module)
        
        # Check if we have enough cases
        if len(selected_case_ids) == 0:
            flash('Enough public cases not available for revision at presemt.', 'warning')
            return redirect(url_for('dashboard'))
        
        # Show warning if we have fewer than expected
        if len(selected_case_ids) < 36:
            flash(f'Started revision with {len(selected_case_ids)} available cases. Some modules need more cases for full coverage.', 'info')
        
        
        # Create new revision session
        revision_session = RevisionSession(
            user_id=current_user.id,
            case_ids='[]',  # Will be set below
            current_case_index=0
        )
        revision_session.set_case_ids_list(selected_case_ids)
        
        db.session.add(revision_session)
        db.session.commit()
        
        
        # Redirect to first case
        if selected_case_ids:
            first_case_id = selected_case_ids[0]
            flash(f'Started balanced revision session with {len(selected_case_ids)} cases!', 'success')
            return redirect(url_for('view_revision_case', session_id=revision_session.id, case_index=0))
        else:
            flash('No cases available for revision.', 'warning')
            return redirect(url_for('dashboard'))
    
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        flash(f'Error starting revision session: {str(e)}', 'danger')
        return redirect(url_for('dashboard'))


@app.route('/revision/session/<int:session_id>/case/<int:case_index>')
@login_required
def view_revision_case(session_id, case_index):
    """
    View a case within a revision session.
    Tracks case viewing in revision history.
    """
    from models import RevisionSession, RevisionHistory, Case, FRCRModule
    
    # Get the revision session
    revision_session = RevisionSession.query.filter_by(
        id=session_id,
        user_id=current_user.id  # Security: ensure user owns this session
    ).first()
    
    if not revision_session:
        flash('Revision session not found or access denied.', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get case IDs from session
    case_ids = revision_session.get_case_ids_list()
    
    # Validate case_index
    if case_index < 0 or case_index >= len(case_ids):
        flash('Invalid case index.', 'danger')
        return redirect(url_for('dashboard'))
    
    # Get the case
    case_id = case_ids[case_index]
    case = Case.query.get(case_id)
    
    if not case:
        flash('Case not found.', 'danger')
        return redirect(url_for('dashboard'))
    
    # Update revision session progress
    revision_session.current_case_index = case_index
    
    # Track in revision history (create or update)
    history = RevisionHistory.query.filter_by(
        user_id=current_user.id,
        case_id=case_id
    ).first()
    
    if history:
        # Update existing history
        history.last_seen_at = datetime.utcnow()
        history.times_seen += 1
    else:
        # Create new history entry
        history = RevisionHistory(
            user_id=current_user.id,
            case_id=case_id,
            module=case.module,
            revision_session_id=session_id,
            times_seen=1
        )
        db.session.add(history)
    
    db.session.commit()
    
    
    # Calculate navigation info
    has_previous = case_index > 0
    has_next = case_index < len(case_ids) - 1
    progress_percent = int((case_index + 1) / len(case_ids) * 100)
    
    # Prepare navigation URLs
    previous_url = url_for('view_revision_case', session_id=session_id, case_index=case_index-1) if has_previous else None
    next_url = url_for('view_revision_case', session_id=session_id, case_index=case_index+1) if has_next else None
    
    # Reuse existing view_case template with additional context
    return render_template('view_case.html',
                         case=case,
                         # Revision session context
                         revision_mode=True,
                         revision_session_id=session_id,
                         case_index=case_index,
                         total_cases=len(case_ids),
                         progress_percent=progress_percent,
                         has_previous=has_previous,
                         has_next=has_next,
                         previous_url=previous_url,
                         next_url=next_url)





# ==================== SPACED REPETITION STUDY SYSTEM ====================


@app.route('/study')
@login_required
def study_dashboard():
    """Study dashboard with stats and module breakdown."""
    from models import FRCRModule, Case, Question, CaseStatus
    from sqlalchemy import func, case as sql_case
    from datetime import date

    user_id = current_user.id
    today = date.today()

    # Overall stats
    total_progress = UserQAProgress.query.filter_by(user_id=user_id).count()

    due_today = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.next_review_date <= today
    ).count()

    mastered = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.repetition_number >= 5,
        UserQAProgress.interval_days >= 21
    ).count()

    learning = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.repetition_number < 5
    ).count()

    total_correct = db.session.query(func.sum(UserQAProgress.times_correct)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_incorrect = db.session.query(func.sum(UserQAProgress.times_incorrect)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_attempts = total_correct + total_incorrect
    accuracy_percent = round((total_correct / total_attempts * 100), 1) if total_attempts > 0 else 0

    # Per-module breakdown
    module_stats = db.session.query(
        Case.module,
        func.count(UserQAProgress.id).label('total'),
        func.sum(sql_case((UserQAProgress.next_review_date <= today, 1), else_=0)).label('due'),
        func.sum(sql_case(
            ((UserQAProgress.repetition_number >= 5) & (UserQAProgress.interval_days >= 21), 1),
            else_=0
        )).label('mastered')
    ).join(Case, UserQAProgress.case_id == Case.id).filter(
        UserQAProgress.user_id == user_id
    ).group_by(Case.module).all()

    modules_data = []
    for module, total, due_count, mastered_count in module_stats:
        if module:
            modules_data.append({
                'module': module,
                'module_name': module.value,
                'total': total or 0,
                'due': due_count or 0,
                'mastered': mastered_count or 0,
                'progress_percent': round(((mastered_count or 0) / total * 100), 1) if total else 0
            })
    modules_data.sort(key=lambda x: list(FRCRModule).index(x['module']))

    # Total available Q&A pairs (published cases)
    total_qa = db.session.query(func.count(Question.id)).join(
        Case, Question.case_id == Case.id
    ).filter(Case.status == CaseStatus.PUBLISHED).scalar() or 0
    new_cards_available = max(0, total_qa - total_progress)

    # All modules with published Q&A pairs (for dropdown — works for new users too)
    available_modules = db.session.query(
        Case.module,
        func.count(Question.id).label('qa_count')
    ).join(
        Question, Question.case_id == Case.id
    ).filter(
        Case.status == CaseStatus.PUBLISHED,
        Case.module.isnot(None)
    ).group_by(Case.module).all()

    all_modules = []
    for module, qa_count in available_modules:
        # Find due count from modules_data if available
        md = next((m for m in modules_data if m['module'] == module), None)
        due_count = md['due'] if md else 0
        all_modules.append({
            'module': module,
            'module_name': module.value,
            'qa_count': qa_count,
            'due': due_count,
        })
    all_modules.sort(key=lambda x: list(FRCRModule).index(x['module']))

    return render_template('study.html',
                           due_today=due_today,
                           mastered=mastered,
                           learning=learning,
                           accuracy_percent=accuracy_percent,
                           total_progress=total_progress,
                           new_cards_available=new_cards_available,
                           modules_data=modules_data,
                           all_modules=all_modules)


@app.route('/study/session')
@login_required
def study_session():
    """Flashcard study session page."""
    from models import FRCRModule

    module_param = request.args.get('module')
    selected_module = None
    if module_param:
        try:
            selected_module = FRCRModule[module_param]
        except KeyError:
            flash('Invalid module selected', 'warning')
            return redirect(url_for('study_dashboard'))

    return render_template('study_session.html',
                           selected_module=selected_module,
                           modules=list(FRCRModule))


def _strip_html_tags(text):
    """Strip HTML tags from text, returning plain text content."""
    if not text:
        return text
    import re
    return re.sub(r'<[^>]+>', '', text).strip()


@app.route('/api/study/cards', methods=['GET'])
@login_required
def get_study_cards():
    """Get next batch of cards for study session (due first, then new)."""
    from models import Question, Answer, Case, FRCRModule, CaseStatus
    from sqlalchemy import func
    from datetime import date

    user_id = current_user.id
    today = date.today()
    module_param = request.args.get('module')
    limit = min(int(request.args.get('limit', 20)), 50)

    selected_module = None
    if module_param:
        try:
            selected_module = FRCRModule[module_param]
        except KeyError:
            return jsonify({'error': 'Invalid module'}), 400

    cards = []

    # 1) Due cards (most overdue first)
    due_query = db.session.query(
        Question.id.label('question_id'),
        Question.question_text,
        Question.case_id,
        Answer.answer_text,
        Case.diagnosis,
        Case.module,
        UserQAProgress.repetition_number,
        UserQAProgress.interval_days
    ).join(
        Answer, (Answer.case_id == Question.case_id) & (Answer.answer_number == Question.question_number)
    ).join(
        Case, Question.case_id == Case.id
    ).join(
        UserQAProgress, (UserQAProgress.question_id == Question.id) & (UserQAProgress.user_id == user_id)
    ).filter(
        Case.status == CaseStatus.PUBLISHED,
        UserQAProgress.next_review_date <= today
    )
    if selected_module:
        due_query = due_query.filter(Case.module == selected_module)
    due_query = due_query.order_by(UserQAProgress.next_review_date.asc())
    due_cards = due_query.limit(limit).all()

    for c in due_cards:
        cards.append({
            'question_id': c.question_id,
            'question_text': c.question_text or '',
            'answer_text': c.answer_text or '',
            'case_id': c.case_id,
            'diagnosis': c.diagnosis,
            'module': c.module.value if c.module else None,
            'is_new': False,
            'repetition_number': c.repetition_number,
            'interval_days': c.interval_days,
        })

    # 2) New cards (fill remaining)
    remaining = limit - len(cards)
    if remaining > 0:
        started_ids = db.session.query(UserQAProgress.question_id).filter(
            UserQAProgress.user_id == user_id
        ).subquery()

        new_query = db.session.query(
            Question.id.label('question_id'),
            Question.question_text,
            Question.case_id,
            Answer.answer_text,
            Case.diagnosis,
            Case.module,
        ).join(
            Answer, (Answer.case_id == Question.case_id) & (Answer.answer_number == Question.question_number)
        ).join(
            Case, Question.case_id == Case.id
        ).filter(
            Case.status == CaseStatus.PUBLISHED,
            Question.id.notin_(started_ids)
        )
        if selected_module:
            new_query = new_query.filter(Case.module == selected_module)
        new_query = new_query.order_by(func.random())
        new_cards = new_query.limit(remaining).all()

        for c in new_cards:
            cards.append({
                'question_id': c.question_id,
                'question_text': c.question_text or '',
                'answer_text': c.answer_text or '',
                'case_id': c.case_id,
                'diagnosis': c.diagnosis,
                'module': c.module.value if c.module else None,
                'is_new': True,
                'repetition_number': 0,
                'interval_days': 0,
            })

    return jsonify({
        'cards': cards,
        'total_returned': len(cards),
        'due_count': len([c for c in cards if not c['is_new']]),
        'new_count': len([c for c in cards if c['is_new']]),
    })


@app.route('/api/study/answer', methods=['POST'])
@login_required
def record_study_answer():
    """Record answer and update SM-2 schedule."""
    from models import Question
    from sm2_algorithm import update_progress_on_answer
    from datetime import date

    data = request.get_json()
    question_id = data.get('question_id')
    quality = data.get('quality')

    if not question_id or quality is None:
        return jsonify({'error': 'Missing required fields'}), 400
    if quality not in [0, 1, 2]:
        return jsonify({'error': 'Quality must be 0, 1, or 2'}), 400

    question = Question.query.get(question_id)
    if not question:
        return jsonify({'error': 'Question not found'}), 404

    progress = UserQAProgress.query.filter_by(
        user_id=current_user.id, question_id=question_id
    ).first()

    if not progress:
        progress = UserQAProgress(
            user_id=current_user.id,
            question_id=question_id,
            case_id=question.case_id,
            ease_factor=2.5,
            interval_days=0,
            repetition_number=0,
            next_review_date=date.today(),
            times_correct=0,
            times_incorrect=0,
        )
        db.session.add(progress)

    update_progress_on_answer(progress, quality)
    db.session.commit()

    today = date.today()
    due_remaining = UserQAProgress.query.filter(
        UserQAProgress.user_id == current_user.id,
        UserQAProgress.next_review_date <= today
    ).count()
    mastered_total = UserQAProgress.query.filter(
        UserQAProgress.user_id == current_user.id,
        UserQAProgress.repetition_number >= 5,
        UserQAProgress.interval_days >= 21
    ).count()

    return jsonify({
        'success': True,
        'next_review_date': progress.next_review_date.isoformat(),
        'interval_days': progress.interval_days,
        'repetition_number': progress.repetition_number,
        'stats': {'due_today': due_remaining, 'mastered': mastered_total},
    })


@app.route('/api/study/stats', methods=['GET'])
@login_required
def get_study_stats():
    """Get overall study statistics for current user."""
    from sqlalchemy import func
    from datetime import date

    user_id = current_user.id
    today = date.today()

    total_progress = UserQAProgress.query.filter_by(user_id=user_id).count()
    due_today = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.next_review_date <= today
    ).count()
    mastered = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.repetition_number >= 5,
        UserQAProgress.interval_days >= 21
    ).count()
    learning = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.repetition_number < 5
    ).count()
    total_correct = db.session.query(func.sum(UserQAProgress.times_correct)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_incorrect = db.session.query(func.sum(UserQAProgress.times_incorrect)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_attempts = total_correct + total_incorrect
    accuracy_percent = round((total_correct / total_attempts * 100), 1) if total_attempts > 0 else 0

    return jsonify({
        'total_progress': total_progress,
        'due_today': due_today,
        'mastered': mastered,
        'learning': learning,
        'accuracy_percent': accuracy_percent,
    })


# ==================== PRACTICE LANDING PAGE ====================

@app.route('/practice')
@login_required
def practice_landing():
    """Practice landing page with Case Q&A, SBA, and Viva cards."""
    from models import LearningQuestion, LearningQuestionProgress
    from sqlalchemy import func
    from datetime import date

    user_id = current_user.id
    today = date.today()

    # Case Q&A stats (reuse study stats logic)
    qa_due_today = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.next_review_date <= today
    ).count()
    qa_mastered = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.repetition_number >= 5,
        UserQAProgress.interval_days >= 21
    ).count()
    total_correct = db.session.query(func.sum(UserQAProgress.times_correct)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_incorrect = db.session.query(func.sum(UserQAProgress.times_incorrect)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_attempts = total_correct + total_incorrect
    qa_accuracy = round((total_correct / total_attempts * 100), 1) if total_attempts > 0 else 0

    # SBA stats
    sba_total = LearningQuestion.query.filter_by(question_type='sba').count()
    sba_attempted = LearningQuestionProgress.query.join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'sba'
    ).count()
    sba_avg = db.session.query(func.avg(LearningQuestionProgress.score)).join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'sba'
    ).scalar()
    sba_avg_score = round(sba_avg, 1) if sba_avg else 0

    # Viva stats
    viva_total = LearningQuestion.query.filter_by(question_type='viva').count()
    viva_attempted = LearningQuestionProgress.query.join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'viva'
    ).count()
    viva_avg = db.session.query(func.avg(LearningQuestionProgress.score)).join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'viva'
    ).scalar()
    viva_avg_score = round(viva_avg, 1) if viva_avg else 0

    return render_template('practice_landing.html',
        qa_due_today=qa_due_today,
        qa_mastered=qa_mastered,
        qa_accuracy=qa_accuracy,
        sba_total=sba_total,
        sba_attempted=sba_attempted,
        sba_avg_score=sba_avg_score,
        viva_total=viva_total,
        viva_attempted=viva_attempted,
        viva_avg_score=viva_avg_score)


@app.route('/api/learning/progress', methods=['POST'])
@login_required
def record_learning_progress():
    """Record SBA/Viva self-assessment score."""
    from models import LearningQuestion, LearningQuestionProgress

    data = request.get_json()
    question_id = data.get('question_id')
    score = data.get('score')

    if question_id is None or score is None:
        return jsonify({'error': 'question_id and score required'}), 400

    # Validate question exists
    question = LearningQuestion.query.get(question_id)
    if not question:
        return jsonify({'error': 'Question not found'}), 404

    # Upsert progress
    progress = LearningQuestionProgress.query.filter_by(
        user_id=current_user.id,
        learning_question_id=question_id
    ).first()

    if progress:
        progress.score = score
        progress.best_score = max(progress.best_score, score)
        progress.times_attempted += 1
        progress.last_attempted_at = datetime.utcnow()
    else:
        progress = LearningQuestionProgress(
            user_id=current_user.id,
            learning_question_id=question_id,
            score=score,
            best_score=score,
            times_attempted=1,
            last_attempted_at=datetime.utcnow()
        )
        db.session.add(progress)

    db.session.commit()

    return jsonify({
        'success': True,
        'score': progress.score,
        'best_score': progress.best_score,
        'times_attempted': progress.times_attempted
    })


@app.route('/api/practice/stats', methods=['GET'])
@login_required
def get_practice_stats():
    """Aggregate practice stats for dashboard."""
    from models import LearningQuestion, LearningQuestionProgress
    from sqlalchemy import func
    from datetime import date

    user_id = current_user.id
    today = date.today()

    # Case Q&A
    qa_due_today = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.next_review_date <= today
    ).count()
    qa_mastered = UserQAProgress.query.filter(
        UserQAProgress.user_id == user_id,
        UserQAProgress.repetition_number >= 5,
        UserQAProgress.interval_days >= 21
    ).count()
    total_correct = db.session.query(func.sum(UserQAProgress.times_correct)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_incorrect = db.session.query(func.sum(UserQAProgress.times_incorrect)).filter(
        UserQAProgress.user_id == user_id
    ).scalar() or 0
    total_attempts = total_correct + total_incorrect
    qa_accuracy = round((total_correct / total_attempts * 100), 1) if total_attempts > 0 else 0

    # SBA
    sba_attempted = LearningQuestionProgress.query.join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'sba'
    ).count()
    sba_avg = db.session.query(func.avg(LearningQuestionProgress.score)).join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'sba'
    ).scalar()

    # Viva
    viva_attempted = LearningQuestionProgress.query.join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'viva'
    ).count()
    viva_avg = db.session.query(func.avg(LearningQuestionProgress.score)).join(LearningQuestion).filter(
        LearningQuestionProgress.user_id == user_id,
        LearningQuestion.question_type == 'viva'
    ).scalar()

    return jsonify({
        'qa': {
            'due_today': qa_due_today,
            'mastered': qa_mastered,
            'accuracy': qa_accuracy
        },
        'sba': {
            'attempted': sba_attempted,
            'avg_score': round(sba_avg, 1) if sba_avg else 0
        },
        'viva': {
            'attempted': viva_attempted,
            'avg_score': round(viva_avg, 1) if viva_avg else 0
        }
    })


# ==================== LEARN: SBA & VIVA PRACTICE ====================

LEARNING_BODY_SECTIONS = [
    'Head and Neck', 'Brain', 'Spine', 'Thorax', 'Cardiac',
    'Abdomen', 'Liver', 'Renal', 'Pelvis', 'Breast',
    'MSK', 'Trauma', 'Vascular', 'Paediatric',
]

LEARNING_MODALITIES = [
    'CT with contrast', 'CT without contrast', 'CT with and without contrast',
    'MRI with contrast', 'MRI without contrast', 'MRI with and without contrast',
    'Ultrasound', 'X-ray', 'Fluoroscopy', 'Nuclear Medicine', 'PET-CT',
]


FRCR_MODULES = [
    'Cardiothoracic and Vascular',
    'Musculoskeletal and Trauma',
    'Gastrointestinal',
    'Genitourinary, Adrenal, O&G and Breast',
    'Paediatric',
    'CNS and Head & Neck',
]


def _learn_questions(question_type):
    """Shared logic for SBA and Viva browse pages."""
    from models import LearningQuestion, LearningQuestionProgress, LearningQuestionReference
    from sqlalchemy import func

    section = request.args.get('section', '')
    modality = request.args.get('modality', '')
    module = request.args.get('module', '')

    query = LearningQuestion.query.filter_by(question_type=question_type)
    if section:
        query = query.filter_by(body_section=section)
    if modality:
        query = query.filter_by(modality=modality)
    if module:
        query = query.filter_by(module=module)

    questions = query.order_by(LearningQuestion.created_at.desc()).all()

    # Counts per section for sidebar
    section_counts = dict(
        db.session.query(LearningQuestion.body_section, func.count(LearningQuestion.id))
        .filter_by(question_type=question_type)
        .group_by(LearningQuestion.body_section)
        .all()
    )

    # Counts per module
    module_counts = dict(
        db.session.query(LearningQuestion.module, func.count(LearningQuestion.id))
        .filter(LearningQuestion.question_type == question_type, LearningQuestion.module.isnot(None))
        .group_by(LearningQuestion.module)
        .all()
    )

    # User progress keyed by question ID
    user_progress = {}
    # Eager-load references keyed by question ID
    question_refs = {}
    if questions:
        q_ids = [q.id for q in questions]
        progress_rows = LearningQuestionProgress.query.filter(
            LearningQuestionProgress.user_id == current_user.id,
            LearningQuestionProgress.learning_question_id.in_(q_ids)
        ).all()
        user_progress = {p.learning_question_id: {
            'score': p.score, 'best_score': p.best_score, 'times_attempted': p.times_attempted
        } for p in progress_rows}

        ref_rows = LearningQuestionReference.query.filter(
            LearningQuestionReference.learning_question_id.in_(q_ids)
        ).order_by(LearningQuestionReference.ref_number).all()
        for r in ref_rows:
            question_refs.setdefault(r.learning_question_id, []).append(r)

    is_admin = current_user.is_authenticated and hasattr(current_user, 'role') and str(current_user.role.value) == 'admin'

    return render_template('learn_questions.html',
                           question_type=question_type,
                           questions=questions,
                           body_sections=LEARNING_BODY_SECTIONS,
                           modalities=LEARNING_MODALITIES,
                           frcr_modules=FRCR_MODULES,
                           section_counts=section_counts,
                           module_counts=module_counts,
                           selected_section=section,
                           selected_modality=modality,
                           selected_module=module,
                           user_progress=user_progress,
                           question_refs=question_refs,
                           is_admin=is_admin,
                           total_count=LearningQuestion.query.filter_by(question_type=question_type).count())


@app.route('/learn/sba')
@login_required
def learn_sba():
    """Browse SBA practice questions by body section, modality, and module."""
    return _learn_questions('sba')


@app.route('/learn/viva')
@login_required
def learn_viva():
    """Browse Viva practice questions by body section, modality, and module."""
    return _learn_questions('viva')


@app.route('/learn/sba/<int:question_id>')
@login_required
def learn_sba_single(question_id):
    """View a single SBA question (linkable from search)."""
    from models import LearningQuestion
    q = LearningQuestion.query.get_or_404(question_id)
    if q.question_type != 'sba':
        abort(404)
    return _learn_single_question(q)


@app.route('/learn/viva/<int:question_id>')
@login_required
def learn_viva_single(question_id):
    """View a single Viva question (linkable from search)."""
    from models import LearningQuestion
    q = LearningQuestion.query.get_or_404(question_id)
    if q.question_type != 'viva':
        abort(404)
    return _learn_single_question(q)


def _learn_single_question(q):
    """Render a single learning question reusing the browse template."""
    from models import LearningQuestionProgress, LearningQuestionReference

    user_progress = {}
    progress = LearningQuestionProgress.query.filter_by(
        user_id=current_user.id, learning_question_id=q.id
    ).first()
    if progress:
        user_progress[q.id] = {
            'score': progress.score, 'best_score': progress.best_score,
            'times_attempted': progress.times_attempted
        }

    refs = LearningQuestionReference.query.filter_by(
        learning_question_id=q.id
    ).order_by(LearningQuestionReference.ref_number).all()
    question_refs = {q.id: refs} if refs else {}

    is_admin = current_user.is_authenticated and hasattr(current_user, 'role') and str(current_user.role.value) == 'admin'

    # Load CI data for this learning question
    ai_cross_links = []
    ai_summary = None
    ai_search_tags = None
    try:
        ci = ContentIntelligence.query.filter_by(
            content_type='learning_question', content_id=q.id
        ).first()
        if ci:
            ai_summary = ci.summary
            ai_search_tags = ci.search_tags
            if ci.cross_links_json:
                import json as _json
                _links = _json.loads(ci.cross_links_json)
                ai_cross_links = [l for l in _links if l.get('url')]
    except Exception:
        pass

    return render_template('learn_questions.html',
                           question_type=q.question_type,
                           questions=[q],
                           body_sections=LEARNING_BODY_SECTIONS,
                           modalities=LEARNING_MODALITIES,
                           frcr_modules=FRCR_MODULES,
                           section_counts={},
                           module_counts={},
                           selected_section='',
                           selected_modality='',
                           selected_module='',
                           user_progress=user_progress,
                           question_refs=question_refs,
                           is_admin=is_admin,
                           total_count=1,
                           single_question=True,
                           ai_summary=ai_summary,
                           ai_search_tags=ai_search_tags,
                           ai_cross_links=ai_cross_links,
                           ai_clinical_notes=[])


# --- Admin API: Learning Question CRUD ---

@app.route('/api/learning/<int:question_id>', methods=['GET'])
@login_required
def get_learning_question(question_id):
    """Fetch a learning question for the edit modal."""
    from models import LearningQuestion, LearningQuestionReference
    q = LearningQuestion.query.get_or_404(question_id)
    refs = LearningQuestionReference.query.filter_by(
        learning_question_id=question_id
    ).order_by(LearningQuestionReference.ref_number).all()
    return jsonify({
        'id': q.id,
        'question_type': q.question_type,
        'title': q.title,
        'body_section': q.body_section,
        'modality': q.modality,
        'module': q.module,
        'tags': q.tags,
        'description': q.description,
        'html_content': q.html_content,
        'source_report_context': q.source_report_context,
        'created_at': q.created_at.isoformat() if q.created_at else None,
        'references': [r.to_dict() for r in refs],
    })


@app.route('/api/learning/<int:question_id>', methods=['PUT'])
@login_required
def update_learning_question(question_id):
    """Update a learning question (admin only)."""
    from models import LearningQuestion, UserRole
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403

    q = LearningQuestion.query.get_or_404(question_id)
    data = request.get_json() or {}

    if 'title' in data:
        q.title = (data['title'] or '').strip() or None
    if 'body_section' in data:
        q.body_section = (data['body_section'] or '').strip() or None
    if 'modality' in data:
        q.modality = (data['modality'] or '').strip() or None
    if 'module' in data:
        q.module = (data['module'] or '').strip() or None
    if 'tags' in data:
        q.tags = (data['tags'] or '').strip() or None
    if 'description' in data:
        q.description = (data['description'] or '').strip() or None
    if 'html_content' in data:
        new_html = (data['html_content'] or '').strip()
        if new_html:
            import hashlib
            q.html_content = new_html
            q.content_hash = hashlib.sha256(new_html.encode()).hexdigest()

    db.session.commit()
    return jsonify({'success': True, 'id': q.id})


@app.route('/api/learning/<int:question_id>', methods=['DELETE'])
@login_required
def delete_learning_question(question_id):
    """Delete a learning question (admin only). Cascade deletes refs and progress."""
    from models import LearningQuestion, LearningQuestionProgress, UserRole
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403

    q = LearningQuestion.query.get_or_404(question_id)
    # Delete progress rows first (no cascade on that relationship)
    LearningQuestionProgress.query.filter_by(learning_question_id=question_id).delete()
    db.session.delete(q)  # cascade deletes references
    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/learning/<int:question_id>/references', methods=['GET'])
@login_required
def list_learning_references(question_id):
    """List all references for a learning question."""
    from models import LearningQuestionReference
    refs = LearningQuestionReference.query.filter_by(
        learning_question_id=question_id
    ).order_by(LearningQuestionReference.ref_number).all()
    return jsonify({'references': [r.to_dict() for r in refs]})


@app.route('/api/learning/<int:question_id>/references', methods=['POST'])
@login_required
def add_learning_reference(question_id):
    """Add a reference to a learning question (admin only)."""
    from models import LearningQuestion, LearningQuestionReference, UserRole
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403

    LearningQuestion.query.get_or_404(question_id)
    data = request.get_json() or {}
    title = (data.get('title') or '').strip()
    url = (data.get('url') or '').strip()
    if not title or not url:
        return jsonify({'error': 'title and url are required'}), 400

    max_ref = db.session.query(db.func.max(LearningQuestionReference.ref_number)).filter_by(
        learning_question_id=question_id
    ).scalar() or 0

    ref = LearningQuestionReference(
        learning_question_id=question_id,
        ref_number=max_ref + 1,
        title=title,
        url=url,
        journal=(data.get('journal') or '').strip() or None,
        year=(data.get('year') or '').strip() or None,
    )
    db.session.add(ref)
    db.session.commit()
    return jsonify({'success': True, 'reference': ref.to_dict()}), 201


@app.route('/api/learning/<int:question_id>/references/<int:ref_id>', methods=['DELETE'])
@login_required
def delete_learning_reference(question_id, ref_id):
    """Delete a reference from a learning question (admin only)."""
    from models import LearningQuestionReference, UserRole
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403

    ref = LearningQuestionReference.query.filter_by(id=ref_id, learning_question_id=question_id).first_or_404()
    db.session.delete(ref)
    db.session.commit()
    return jsonify({'success': True})


@app.route('/modules')
@login_required
def modules_view():
    """Display all FRCR modules"""
    from models import FRCRModule, Case, AgeGroup
    from sqlalchemy import or_

    # Prepare module data with case counts
    modules_data = []
    module_icons = {
        'CARDIOTHORACIC_VASCULAR': 'fas fa-heart',
        'MUSCULOSKELETAL_TRAUMA': 'fas fa-bone',
        'GASTROINTESTINAL': 'fas fa-stomach',
        'GENITOURINARY_BREAST': 'fas fa-venus',
        'PAEDIATRIC': 'fas fa-baby',
        'CNS_HEAD_NECK': 'fas fa-brain'
    }
    
    module_descriptions = {
        'CARDIOTHORACIC_VASCULAR': 'Heart, lungs, chest, and vascular imaging',
        'MUSCULOSKELETAL_TRAUMA': 'Bones, joints, and trauma imaging',
        'GASTROINTESTINAL': 'Abdominal organs, liver, biliary, pancreas',
        'GENITOURINARY_BREAST': 'Urinary, reproductive, and breast imaging',
        'PAEDIATRIC': 'Neonatal and paediatric cases',
        'CNS_HEAD_NECK': 'Brain, spine, and head & neck imaging'
    }
    
    for module in FRCRModule:
        if module == FRCRModule.PAEDIATRIC:
            case_count = Case.query.filter(
                Case.is_public == True,
                or_(Case.module == module, Case.age_group == AgeGroup.PEDIATRIC)
            ).count()
        else:
            case_count = Case.query.filter_by(module=module, is_public=True).count()
        modules_data.append({
            'value': module.name,
            'display_name': module.value,
            'icon': module_icons.get(module.name, 'fas fa-folder'),
            'description': module_descriptions.get(module.name, ''),
            'case_count': case_count
        })
    
    return render_template('modules_view.html', modules=modules_data)


@app.route('/modules/<module>')
@login_required
def cases_by_module(module):
    """Show cases filtered by module"""
    from models import FRCRModule, BodyPart, Case, CandidateNote, AgeGroup
    from sqlalchemy import or_

    # Validate module
    try:
        module_enum = FRCRModule[module]
    except KeyError:
        return redirect(url_for('modules_view'))

    # Get filters from query params
    body_part_filter = request.args.get('body_part', '')
    search_query = request.args.get('q', '')

    # Build query — PAEDIATRIC module also includes cases with age_group=PEDIATRIC
    if module_enum == FRCRModule.PAEDIATRIC:
        query = Case.query.filter(
            Case.is_public == True,
            or_(Case.module == module_enum, Case.age_group == AgeGroup.PEDIATRIC)
        )
    else:
        query = Case.query.filter_by(module=module_enum, is_public=True)
    
    if body_part_filter:
        try:
            body_part_enum = BodyPart[body_part_filter]
            query = query.filter_by(body_part=body_part_enum)
        except KeyError:
            pass
    
    if search_query:
        query = query.filter(Case.diagnosis.ilike(f'%{search_query}%'))
    
    cases = query.order_by(Case.id).all()
    
    # Prepare case data
    cases_data = []
    for case in cases:
        # Check if user has notes
        has_notes = CandidateNote.query.filter_by(case_id=case.id, user_id=current_user.id).first() is not None
        
        cases_data.append({
            'id': case.id,
            'diagnosis': case.diagnosis,
            'module_display': case.module.value if case.module else 'N/A',
            'body_part_display': case.body_part.value if case.body_part else 'N/A',
            'image_count': len(case.images),
            'has_notes': has_notes,
            'is_public': case.is_public
        })
    
    # Get all body parts for filter
    body_parts = [{'value': bp.name, 'display_name': bp.value} for bp in BodyPart]
    
    return render_template('cases_list.html',
                         cases=cases_data,
                         module_filter=module_enum.value,
                         module_name=module_enum.name,  # Pass enum name for URL building
                         body_parts=body_parts,
                         body_part_selected=body_part_filter,
                         search_query=search_query,
                         list_source='module')


@app.route('/cases')
@login_required
def all_cases_view():
    if getattr(current_user, 'role', None) == UserRole.STUDENT:
        return redirect(url_for('student_cases_list'))
    from models import BodyPart, AgeGroup, FRCRModule, CaseStatus, CandidateNote, ImportedCaseStaging

    module_filter = request.args.get('module', '')
    body_part_filter = request.args.get('body_part', '')
    age_group_filter = request.args.get('age_group', '')
    status_filter = request.args.get('status', '')
    search_query = request.args.get('q', '')

    query = Case.query

    if module_filter:
        try:
            module_enum = FRCRModule[module_filter]
            query = query.filter_by(module=module_enum)
        except KeyError:
            module_filter = ''

    if body_part_filter:
        try:
            body_part_enum = BodyPart[body_part_filter]
            query = query.filter_by(body_part=body_part_enum)
        except KeyError:
            body_part_filter = ''

    if age_group_filter:
        try:
            age_group_enum = AgeGroup[age_group_filter]
            query = query.filter_by(age_group=age_group_enum)
        except KeyError:
            age_group_filter = ''

    if status_filter:
        try:
            status_enum = CaseStatus[status_filter]
            query = query.filter_by(status=status_enum)
        except KeyError:
            status_filter = ''

    if search_query:
        query = query.filter(Case.diagnosis.ilike(f'%{search_query}%'))

    # Pagination
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    per_page = min(per_page, 200)
    pagination = query.order_by(Case.id.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )
    cases = pagination.items

    cases_data = []
    for case in cases:
        has_notes = CandidateNote.query.filter_by(case_id=case.id, user_id=current_user.id).first() is not None
        cases_data.append({
            'id': case.id,
            'diagnosis': case.diagnosis,
            'module_display': case.module.value if case.module else 'N/A',
            'body_part_display': case.body_part.value if case.body_part else 'N/A',
            'age_group_display': case.age_group.value if case.age_group else 'N/A',
            'image_count': len(case.images),
            'has_notes': has_notes,
            'is_public': case.is_public
        })

    body_parts = [{'value': bp.name, 'display_name': bp.value} for bp in BodyPart]
    age_groups = [{'value': ag.name, 'display_name': ag.value} for ag in AgeGroup]
    all_modules = [{'value': m.name, 'display_name': m.value} for m in FRCRModule]
    status_options = [{'value': s.name, 'display_name': s.value} for s in CaseStatus]
    pending_staging_count = ImportedCaseStaging.query.filter_by(enrichment_status='pending').count()

    return render_template('cases_list.html',
                           cases=cases_data,
                           module_filter=module_filter,
                           module_name=module_filter,  # In admin view, module_filter is already the enum name
                           module_selected=module_filter,
                           all_modules=all_modules,
                           body_parts=body_parts,
                           body_part_selected=body_part_filter,
                           age_groups=age_groups,
                           age_group_selected=age_group_filter,
                           status_options=status_options,
                           status_selected=status_filter,
                           pending_staging_count=pending_staging_count,
                           search_query=search_query,
                           list_source='admin',
                           pagination=pagination,
                           page=page,
                           per_page=per_page)


@app.route('/student-cases')
@login_required
def student_cases_list():
    from models import BodyPart, AgeGroup, FRCRModule, CandidateNote, CaseFlag, CaseStatus
    from sqlalchemy import or_

    module_filter = request.args.get('module', '')
    body_part_filter = request.args.get('body_part', '')
    age_group_filter = request.args.get('age_group', '')
    search_query = request.args.get('q', '')
    flagged_filter = request.args.get('flagged') == '1'

    query = Case.query.filter_by(status=CaseStatus.PUBLISHED)

    if module_filter:
        try:
            module_enum = FRCRModule[module_filter]
            if module_enum == FRCRModule.PAEDIATRIC:
                query = query.filter(
                    or_(Case.module == module_enum, Case.age_group == AgeGroup.PEDIATRIC)
                )
            else:
                query = query.filter_by(module=module_enum)
        except KeyError:
            module_filter = ''

    if body_part_filter:
        try:
            body_part_enum = BodyPart[body_part_filter]
            query = query.filter_by(body_part=body_part_enum)
        except KeyError:
            body_part_filter = ''

    if age_group_filter:
        try:
            age_group_enum = AgeGroup[age_group_filter]
            query = query.filter_by(age_group=age_group_enum)
        except KeyError:
            age_group_filter = ''

    if search_query:
        query = query.filter(Case.diagnosis.ilike(f'%{search_query}%'))

    if flagged_filter:
        query = query.join(CaseFlag).filter(CaseFlag.user_id == current_user.id)

    cases = query.order_by(Case.id.desc()).all()

    cases_data = []
    for case in cases:
        has_notes = CandidateNote.query.filter_by(case_id=case.id, user_id=current_user.id).first() is not None
        flagged = CaseFlag.query.filter_by(case_id=case.id, user_id=current_user.id).first() is not None
        cases_data.append({
            'id': case.id,
            'diagnosis': case.diagnosis,
            'module_display': case.module.value if case.module else 'N/A',
            'body_part_display': case.body_part.value if case.body_part else 'N/A',
            'age_group_display': case.age_group.value if case.age_group else 'N/A',
            'image_count': len(case.images),
            'has_notes': has_notes,
            'flagged': flagged,
            'is_public': case.is_public
        })

    body_parts = [{'value': bp.name, 'display_name': bp.value} for bp in BodyPart]
    age_groups = [{'value': ag.name, 'display_name': ag.value} for ag in AgeGroup]
    all_modules = [{'value': m.name, 'display_name': m.value} for m in FRCRModule]

    return render_template('student_cases_list.html',
                           cases=cases_data,
                           module_filter=module_filter,
                           module_name=module_filter,  # In student view, module_filter is already the enum name
                           module_selected=module_filter,
                           all_modules=all_modules,
                           body_parts=body_parts,
                           body_part_selected=body_part_filter,
                           age_groups=age_groups,
                           age_group_selected=age_group_filter,
                           search_query=search_query,
                           flagged_filter=flagged_filter,
                           list_source='student')


@app.route('/student/cases/<int:case_id>/flag', methods=['POST'])
@login_required
def flag_case(case_id):
    from models import CaseFlag, CaseStatus

    if getattr(current_user, 'role', None) != UserRole.STUDENT:
        return jsonify({'error': 'Only students can flag cases'}), 403

    case = Case.query.get(case_id)
    if not case or case.status != CaseStatus.PUBLISHED:
        return jsonify({'error': 'Case not found or not public'}), 404

    existing = CaseFlag.query.filter_by(user_id=current_user.id, case_id=case_id).first()
    if existing:
        return jsonify({'success': True, 'message': 'Case already flagged'}), 200

    flag = CaseFlag(user_id=current_user.id, case_id=case_id)
    db.session.add(flag)
    db.session.commit()
    return jsonify({'success': True})


@app.route('/student/cases/<int:case_id>/unflag', methods=['POST'])
@login_required
def unflag_case(case_id):
    from models import CaseFlag

    if getattr(current_user, 'role', None) != UserRole.STUDENT:
        return jsonify({'error': 'Only students can unflag cases'}), 403

    flag = CaseFlag.query.filter_by(user_id=current_user.id, case_id=case_id).first()
    if not flag:
        return jsonify({'success': True, 'message': 'Case not flagged'}), 200

    db.session.delete(flag)
    db.session.commit()
    return jsonify({'success': True})


@app.route('/profile')
@login_required
def student_profile():
    """Student profile page"""
    return render_template('profile.html')


@app.route('/admin')
@login_required
def admin_dashboard():
    """Admin dashboard - only accessible to admins"""
    if current_user.role != UserRole.ADMIN:
        return redirect(url_for('dashboard'))
    return render_template('admin_dashboard.html')


@app.route('/admin/staging-cases')
@login_required
def review_staging_cases():
    """Review and manage staging cases - ADMIN ONLY"""
    from models import ImportedCaseStaging
    
    if current_user.role != UserRole.ADMIN:
        return redirect(url_for('dashboard'))
    
    # Get status filter from query params
    status_filter = request.args.get('status', '')
    
    # Build query
    query = ImportedCaseStaging.query
    
    if status_filter == 'pending':
        query = query.filter(ImportedCaseStaging.enrichment_status == 'pending')
    elif status_filter == 'enriched':
        query = query.filter(ImportedCaseStaging.enrichment_status == 'enriched')
    elif status_filter == 'rejected':
        query = query.filter(ImportedCaseStaging.enrichment_status == 'rejected')
    
    # Get counts
    pending_count = ImportedCaseStaging.query.filter_by(enrichment_status='pending').count()
    enriched_count = ImportedCaseStaging.query.filter_by(enrichment_status='enriched').count()
    rejected_count = ImportedCaseStaging.query.filter_by(enrichment_status='rejected').count()
    
    # Get cases ordered by created_at desc
    cases = query.order_by(ImportedCaseStaging.created_at.desc()).all()
    
    return render_template('staging_cases_list.html',
                         cases=cases,
                         status_filter=status_filter,
                         pending_count=pending_count,
                         enriched_count=enriched_count,
                         rejected_count=rejected_count)


@app.route('/case-list')
@login_required
def case_list():
    """Case management page - list, create, edit, delete cases"""
    if current_user.role not in [UserRole.ADMIN, UserRole.CONTENT_MANAGER]:
        return redirect(url_for('dashboard'))
    return render_template('case_list.html')


# ==================== SETUP WORKFLOW (ADMIN ONLY) ====================

# REMOVED: Session management not needed for student revision app
# @app.route('/setup/sessions')
# @login_required
# def setup_sessions():
#     """Manage exam sessions - ADMIN ONLY (Legacy from examiner app)"""
#     if not current_user.is_admin:
#         return redirect(url_for('dashboard'))
#     return render_template('setup_sessions.html')


# REMOVED: Case management now handled in admin dashboard
# @app.route('/setup/cases')
# @login_required
# def setup_cases():
#     """Case bank management - ADMIN ONLY"""
#     if not current_user.is_admin:
#         return redirect(url_for('dashboard'))
#     return render_template('setup_cases.html')


# REMOVED: Not needed for student app
# @app.route('/setup/candidates')
# @login_required
# def setup_candidates():
#     """Candidate management"""
#     return render_template('setup_candidates.html')


# ==================== EXAM WORKFLOW (REMOVED FOR STUDENT APP) ====================

# REMOVED: Exam session/candidate/packet management not needed
# @app.route('/exam/start')
# @login_required
# def exam_start():
#     """Start exam - select candidate"""
#     return render_template('exam_start.html')

# @app.route('/prepare-exam')
# @login_required
# def prepare_exam():
#     """Deprecated - redirects to new setup"""
#     return redirect(url_for('setup_sessions'))

# @app.route('/api/exam/sessions')
# @login_required
# def get_exam_sessions():
#     """Get all exam sessions"""
#     sessions = ExamSession.query.filter_by(user_id=current_user.id).order_by(ExamSession.created_at.desc()).all()
#     return jsonify([{
#         'id': s.id,
#         'session_name': s.session_name,
#         'exam_date': s.exam_date.strftime('%Y-%m-%d'),
#         'exam_time': s.exam_time,
#         'created_at': s.created_at.strftime('%Y-%m-%d %H:%M:%S')
#     } for s in sessions])

# @app.route('/api/exam/create', methods=['POST'])
# @login_required
# def create_exam():
#     """Create a new exam session"""
#     data = request.get_json()
#     
#     exam_date = datetime.strptime(data['exam_date'], '%Y-%m-%d').date()
#     exam_time = data['exam_time']
#     
#     # Format session name: "05 Jan 2026 1:30 PM Exam Session"
#     date_str = exam_date.strftime('%d %b %Y')
#     
#     # Convert 24-hour time to 12-hour format with AM/PM
#     time_obj = datetime.strptime(exam_time, '%H:%M').time()
#     time_str = time_obj.strftime('%I:%M %p')
#     
#     session_name = f"{date_str} {time_str} Exam Session"
#     
#     exam = ExamSession(
#         user_id=current_user.id,
#         exam_date=exam_date,
#         exam_time=exam_time,
#         session_name=session_name
#     )
#     db.session.add(exam)
#     db.session.commit()
#     
#     return jsonify({
#         'exam_id': exam.id,
#         'session_name': session_name,
#         'message': f'Exam session "{session_name}" created'
#     })

# @app.route('/api/packet/create', methods=['POST'])
# @login_required
# def create_packet():
#     """Create a new packet"""
#     data = request.get_json()
#     
#     packet = Packet(
#         exam_id=data['exam_id'],
#         packet_number=data['packet_number'],
#         packet_id=data['packet_id']
#     )
#     db.session.add(packet)
#     db.session.commit()
#     
#     return jsonify({'packet_id': packet.id, 'message': 'Packet created'})


@app.route('/api/case/next-number', methods=['GET'])
@login_required
def get_next_case_number():
    """Get the next auto-generated case number for a body part"""
    from models import BodyPart
    import re
    
    body_part = request.args.get('body_part', '')
    
    if not body_part:
        return jsonify({'success': False, 'error': 'Body part is required'}), 400
    
    try:
        # Validate body part
        body_part_enum = BodyPart[body_part]
        
        # Create a short code from the body part name (e.g., LUNG_MEDIASTINUM -> LUNGMED)
        # Use first part of name, max 6 chars for readability
        short_code = body_part.replace('_', '').upper()[:6]
        
        # Find the highest existing case number for this body part pattern
        # Pattern: SHORTCODE-XXX
        prefix = f"{short_code}-"
        
        # Query cases with this body part and extract the highest number
        cases_with_pattern = Case.query.filter(
            Case.body_part == body_part_enum,
            Case.case_number.ilike(f"{prefix}%")
        ).all()
        
        max_num = 0
        for case in cases_with_pattern:
            if case.case_number:
                # Extract number from pattern like "CHEST-001"
                match = re.search(r'-(\d+)$', case.case_number)
                if match:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
        
        # Generate next number
        next_num = max_num + 1
        case_number = f"{prefix}{next_num:03d}"
        
        return jsonify({
            'success': True,
            'case_number': case_number,
            'body_part': body_part_enum.value
        })
        
    except KeyError:
        return jsonify({'success': False, 'error': f'Invalid body part: {body_part}'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/case/create', methods=['POST'])
@login_required
def create_case():
    """Create a new case"""
    import json
    import re
    from models import FRCRModule, BodyPart
    
    data = request.get_json()
    
    # Validate required fields
    if not data.get('diagnosis'):
        return jsonify({'error': 'Diagnosis is required'}), 400
    if not data.get('module'):
        return jsonify({'error': 'Module is required'}), 400
    if not data.get('body_part'):
        return jsonify({'error': 'Body Part is required'}), 400
    
    # Extract questions and answers from pairs
    questions = []
    answers = []
    pairs = []
    
    if 'pairs' in data:
        pairs = data['pairs']
        for pair in pairs:
            if pair.get('question_text'):
                questions.append({'question_text': pair['question_text']})
            if pair.get('answer_text'):
                answers.append({'answer_text': pair['answer_text']})
    
    # If questions/answers are provided directly (for backwards compatibility)
    if 'questions' in data:
        questions = data['questions']
    if 'answers' in data:
        answers = data['answers']
    
    # Parse module and body_part enums
    module_enum = None
    if data.get('module'):
        try:
            module_enum = FRCRModule[data['module']]
        except KeyError:
            pass
    
    body_part_enum = None
    if data.get('body_part'):
        try:
            body_part_enum = BodyPart[data['body_part']]
        except KeyError:
            pass

    from models import AgeGroup, CaseStatus
    age_group_enum = None
    if data.get('age_group'):
        try:
            age_group_enum = AgeGroup[data['age_group']]
        except KeyError:
            pass

    status_enum = CaseStatus.DRAFT
    if data.get('status'):
        try:
            status_enum = CaseStatus[data['status']]
        except KeyError:
            pass

    # Auto-generate case_number if not provided and body_part is set
    case_number = data.get('case_number')
    if not case_number and body_part_enum:
        # Generate case number: SHORTCODE-XXX
        short_code = data['body_part'].replace('_', '').upper()[:6]
        prefix = f"{short_code}-"
        
        # Find highest existing number for this body part
        cases_with_pattern = Case.query.filter(
            Case.body_part == body_part_enum,
            Case.case_number.ilike(f"{prefix}%")
        ).all()
        
        max_num = 0
        for c in cases_with_pattern:
            if c.case_number:
                match = re.search(r'-(\d+)$', c.case_number)
                if match:
                    num = int(match.group(1))
                    if num > max_num:
                        max_num = num
        
        case_number = f"{prefix}{max_num + 1:03d}"
    
    # Create case (questions/answers are stored in separate tables now)
    try:
        # Add footer to discussion if it has content
        discussion = data.get('discussion', '')
        if discussion:
            footer = '''<!-- Footer -->
<div style="background: #f3f4f6; padding: 12px 16px; border-top: 1px solid #e5e7eb; margin-top: 20px; border-radius: 0 0 8px 8px;">
    <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px;">
        <img style="width: 30px; height: 30px; object-fit: contain;" src="https://res.cloudinary.com/dx7b7chvn/image/upload/f_auto,q_auto,w_300/v1769503548/frcr-rev-logo-transp_o2hmrq.png" alt="RadiologyInsights Logo">
        <span style="font-size: 0.85em; color: #6b7280;">&copy; All rights reserved RadiologyInsights</span>
    </div>
</div>'''
            discussion = f"{discussion}\n{footer}"
        
        case = Case(
            case_number=case_number,
            diagnosis=data['diagnosis'],
            discussion=discussion,
            module=module_enum,
            body_part=body_part_enum,
            age_group=age_group_enum,
            status=status_enum,
            calculator_slug=data.get('calculator_slug') or None,
            is_public=data.get('is_public', False),
            created_by_user_id=current_user.id
        )
        db.session.add(case)
        db.session.flush()  # Get the case ID
        
        # Create Question and Answer entries in their respective tables
        if pairs:
            for index, pair in enumerate(pairs, start=1):
                question_text = (pair.get('question_text') or '').strip()
                answer_text = (pair.get('answer_text') or '').strip()
                
                # Create question if it has content
                if question_text:
                    question = Question(
                        case_id=case.id,
                        question_number=index,
                        question_text=question_text
                    )
                    db.session.add(question)
                
                # Create answer if it has content
                if answer_text:
                    answer = Answer(
                        case_id=case.id,
                        answer_number=index,
                        answer_text=answer_text
                    )
                    db.session.add(answer)
        
        db.session.commit()
        
        return jsonify({'success': True, 'id': case.id, 'case_id': case.id, 'message': 'Case created'})
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Failed to create case: {str(e)}'}), 500


def get_module_enum_by_name_or_value(module_str):
    """Helper to find FRCRModule enum by name or display value"""
    from models import FRCRModule
    if not module_str:
        return None
    # Try by name first (e.g., "NEURORADIOLOGY")
    try:
        return FRCRModule[module_str]
    except KeyError:
        pass
    # Try by value (e.g., "Neuroradiology")
    for m in FRCRModule:
        if m.value == module_str:
            return m
    return None


def get_case_navigation_context(case_id, list_source, filters):
    """
    Compute previous and next case IDs based on the list source and filters.
    Uses same ordering as each list view for consistent navigation.
    Returns (prev_case_id, next_case_id, nav_params)
    """
    from models import FRCRModule, BodyPart, AgeGroup, CaseStatus, ImportedCaseStaging, CaseFlag
    
    prev_case_id = None
    next_case_id = None
    case_ids = []
    
    # Build nav_params to preserve context in links
    nav_params = {'list_source': list_source}
    nav_params.update(filters)
    
    try:
        if list_source == 'staging':
            # Staging cases don't link directly to view_case
            return None, None, nav_params
            
        elif list_source == 'student':
            # Student cases list - only published, ordered by id DESC (newest first)
            query = Case.query.filter_by(status=CaseStatus.PUBLISHED)
            
            module_enum = get_module_enum_by_name_or_value(filters.get('module'))
            if module_enum:
                query = query.filter_by(module=module_enum)
            
            if filters.get('body_part'):
                try:
                    bp_enum = BodyPart[filters['body_part']]
                    query = query.filter_by(body_part=bp_enum)
                except KeyError:
                    pass
            if filters.get('age_group'):
                try:
                    ag_enum = AgeGroup[filters['age_group']]
                    query = query.filter_by(age_group=ag_enum)
                except KeyError:
                    pass
            if filters.get('q'):
                query = query.filter(Case.diagnosis.ilike(f"%{filters['q']}%"))
            
            # Match student_cases_list ordering: Case.id.desc()
            case_ids = [c.id for c in query.order_by(Case.id.desc()).all()]
            
        elif list_source == 'admin':
            # Admin cases list - all cases, ordered by id DESC (newest first)
            query = Case.query
            
            module_enum = get_module_enum_by_name_or_value(filters.get('module'))
            if module_enum:
                query = query.filter_by(module=module_enum)
            
            if filters.get('body_part'):
                try:
                    bp_enum = BodyPart[filters['body_part']]
                    query = query.filter_by(body_part=bp_enum)
                except KeyError:
                    pass
            if filters.get('age_group'):
                try:
                    ag_enum = AgeGroup[filters['age_group']]
                    query = query.filter_by(age_group=ag_enum)
                except KeyError:
                    pass
            if filters.get('status'):
                try:
                    status_enum = CaseStatus[filters['status']]
                    query = query.filter_by(status=status_enum)
                except KeyError:
                    pass
            if filters.get('q'):
                query = query.filter(Case.diagnosis.ilike(f"%{filters['q']}%"))
            
            # Match all_cases_view ordering: Case.id.desc()
            case_ids = [c.id for c in query.order_by(Case.id.desc()).all()]
            
        elif list_source == 'module':
            # Module-specific list - public cases, ordered by id ASC
            module_enum = get_module_enum_by_name_or_value(filters.get('module'))
            if module_enum:
                query = Case.query.filter_by(module=module_enum, is_public=True)
                
                if filters.get('body_part'):
                    try:
                        bp_enum = BodyPart[filters['body_part']]
                        query = query.filter_by(body_part=bp_enum)
                    except KeyError:
                        pass
                if filters.get('q'):
                    query = query.filter(Case.diagnosis.ilike(f"%{filters['q']}%"))
                
                # Match cases_by_module ordering: Case.id (ascending)
                case_ids = [c.id for c in query.order_by(Case.id).all()]
        else:
            # Default: match user role's default list ordering
            is_student = getattr(current_user, 'role', None) == UserRole.STUDENT
            if is_student:
                case_ids = [c.id for c in Case.query.filter_by(status=CaseStatus.PUBLISHED).order_by(Case.id.desc()).all()]
            else:
                case_ids = [c.id for c in Case.query.order_by(Case.id.desc()).all()]
        
        # Find prev/next based on list order
        if case_id in case_ids:
            idx = case_ids.index(case_id)
            if idx > 0:
                prev_case_id = case_ids[idx - 1]
            if idx < len(case_ids) - 1:
                next_case_id = case_ids[idx + 1]
                
    except Exception as e:
        import traceback
        traceback.print_exc()
    
    return prev_case_id, next_case_id, nav_params


@app.route('/view-case/<int:case_id>')
@login_required
def view_case(case_id):
    """View a specific case with prev/next navigation based on list context"""
    from models import CandidateNote, CaseStatus
    
    case = Case.query.get(case_id)
    if not case:
        return redirect(url_for('dashboard'))

    # Access check: admin/content managers see all; students see public + own cases
    if not has_case_edit_permission(case) and not has_case_view_access(case):
        flash('You do not have access to this case.', 'warning')
        return redirect(url_for('dashboard'))

    # Get user's note for this case
    user_note = CandidateNote.query.filter_by(case_id=case_id, user_id=current_user.id).first()
    
    # Get navigation context from query params
    list_source = request.args.get('list_source', '')
    from_staging = request.args.get('from_staging', '') == 'true'
    
    # Collect filters from query params
    filters = {
        'module': request.args.get('module', ''),
        'body_part': request.args.get('body_part', ''),
        'age_group': request.args.get('age_group', ''),
        'status': request.args.get('status', ''),
        'q': request.args.get('q', ''),
    }
    
    # Compute prev/next
    prev_case_id, next_case_id, nav_params = get_case_navigation_context(case_id, list_source, filters)
    
    # Build query string for nav links
    nav_query_string = '&'.join(f"{k}={v}" for k, v in nav_params.items() if v)
    
    # TNM Staging: show calculator link in Notes tab when diagnosis is cancer and we can map to AJCC
    show_tnm_tab = False
    tnm_staging_url = None
    try:
        from ai_tnm import is_oncologic_diagnosis, _map_to_ajcc_site
        if (case.diagnosis and is_oncologic_diagnosis(case.diagnosis)):
            module_hint = case.module.value if case.module else None
            body_part_hint = case.body_part.value if case.body_part else None
            ajcc = _map_to_ajcc_site(case.diagnosis, module=module_hint, body_part=body_part_hint)
            if ajcc and ajcc.get('section_slug') and ajcc.get('disease_slug'):
                show_tnm_tab = True
                tnm_staging_url = f"/tnm/{ajcc['section_slug']}/{ajcc['disease_slug']}/view?year=2026&from_case={case_id}"
    except Exception:
        pass
    
    # Load AI cross-links and intelligence summary
    ai_cross_links = []
    ai_summary = None
    ai_search_tags = None
    try:
        ci = ContentIntelligence.query.filter_by(
            content_type='case', content_id=case_id
        ).first()
        if ci:
            if ci.cross_links_json:
                import json as _json
                _links = _json.loads(ci.cross_links_json)
                ai_cross_links = [l for l in _links if l.get('url')]
            ai_summary = ci.summary
            ai_search_tags = ci.search_tags
    except Exception:
        pass

    # Load UGI notes matching this case's diagnosis (clinical knowledge from reporting)
    ai_clinical_notes = []
    try:
        if case.diagnosis:
            from models import UserGeneratedIntelligence
            ugi_matches = UserGeneratedIntelligence.query.filter(
                UserGeneratedIntelligence.processing_status == 'processed',
                UserGeneratedIntelligence.diagnosis.ilike(f'%{case.diagnosis[:60]}%'),
            ).limit(3).all()
            for ugi in ugi_matches:
                notes_data = {'diagnosis': ugi.diagnosis}
                try:
                    import json as _j
                    if ugi.notes:
                        notes_data['notes'] = _j.loads(ugi.notes)
                    if ugi.pitfalls:
                        notes_data['pitfalls'] = _j.loads(ugi.pitfalls)
                    if ugi.enriched_differentials:
                        notes_data['differentials'] = _j.loads(ugi.enriched_differentials)
                except (ValueError, TypeError):
                    pass
                if notes_data.get('notes') or notes_data.get('pitfalls'):
                    ai_clinical_notes.append(notes_data)
    except Exception:
        pass

    return render_template('view_case.html',
                         case=case,
                         user_note=user_note,
                         previous_case_id=prev_case_id,
                         next_case_id=next_case_id,
                         from_staging=from_staging,
                         nav_params=nav_params,
                         nav_query_string=nav_query_string,
                         show_tnm_tab=show_tnm_tab,
                         tnm_staging_url=tnm_staging_url,
                         ai_cross_links=ai_cross_links,
                         ai_summary=ai_summary,
                         ai_search_tags=ai_search_tags,
                         ai_clinical_notes=ai_clinical_notes)


# Body part groups for edit-case dropdown (group label -> enum names; must match models.BodyPart)
BODY_PART_GROUPS = [
    ("Cardiovascular", ["CARDIOVASCULAR"]),
    ("Lung and Thorax", ["LUNG_MEDIASTINUM", "CHEST_WALL"]),
    ("Gastrointestinal", ["UPPER_GASTROINTESTINAL", "LOWER_GASTROINTESTINAL", "GASTROINTESTINAL", "HEPATOPANCREATICOBILIARY"]),
    ("Genitourinary and Endocrine", ["ADRENAL", "MALE_GENITAL", "THYROID_PARATHYROID", "SPLEEN", "KUB"]),
    ("Gynaecology and Breast", ["GYNAECOLOGY", "BREAST"]),
    ("Musculoskeletal", ["UPPER_LIMB", "LOWER_LIMB", "BONES", "SOFT_TISSUE"]),
    ("CNS and Head & Neck", ["BRAIN_PITUITARY", "BRAIN_SPINE", "SPINE", "HEAD_NECK"]),
    ("Multi-system", ["MULTISYSTEM"]),
]


@app.route('/edit-case')
def edit_case():
    """Full-page edit interface for a case or staging case"""
    case_id = request.args.get('id', type=int)
    staging_id = request.args.get('staging_id', type=int)
    is_new = request.args.get('new', 'false').lower() == 'true'
    return_to = _validate_return_url(request.args.get('returnTo'))
    status_filter = request.args.get('status', '')
    
    case = None
    staging_case = None
    prev_staging_id = None
    next_staging_id = None
    
    if staging_id:
        # Load staging case for review/enrichment
        from models import ImportedCaseStaging
        staging_case = ImportedCaseStaging.query.get(staging_id)
        if not staging_case:
            return redirect(url_for('dashboard'))
        
        # Compute prev/next staging case IDs (same order as staging list: created_at desc)
        query = ImportedCaseStaging.query
        if status_filter:
            query = query.filter(ImportedCaseStaging.enrichment_status == status_filter)
        staging_ids = [s.id for s in query.order_by(ImportedCaseStaging.created_at.desc()).all()]
        
        if staging_id in staging_ids:
            idx = staging_ids.index(staging_id)
            if idx > 0:
                prev_staging_id = staging_ids[idx - 1]
            if idx < len(staging_ids) - 1:
                next_staging_id = staging_ids[idx + 1]
                
    elif case_id:
        # Load regular case for editing
        case = Case.query.get(case_id)
        if not case:
            return redirect(url_for('dashboard'))
    elif not is_new:
        # Neither staging_id, case_id, nor new - invalid request
        return redirect(url_for('dashboard'))
    
    # Build body part dropdown from enum so it stays in sync with models.BodyPart
    body_part_groups = []
    for label, names in BODY_PART_GROUPS:
        opts = []
        for n in names:
            try:
                b = BodyPart[n]
                opts.append((b.name, b.value))
            except KeyError:
                pass
        if opts:
            body_part_groups.append((label, opts))
    
    return render_template('edit_case.html', 
                         is_new=is_new,
                         return_to=return_to,
                         case=case,
                         staging_case=staging_case,
                         prev_staging_id=prev_staging_id,
                         next_staging_id=next_staging_id,
                         status_filter=status_filter,
                         body_part_groups=body_part_groups,
                         cloudinary_cloud_name=os.environ.get('CLOUDINARY_CLOUD_NAME', ''),
                         cloudinary_upload_preset=os.environ.get('CLOUDINARY_UPLOAD_PRESET', ''))




# REMOVED: Session management routes (examiner-specific)
# @app.route('/manage-session/<int:session_id>')
# def manage_session(session_id):
#     """Manage exam session - edit packets and candidates"""
#     exam = ExamSession.query.get(session_id)
#     
#     if not exam:
#         return redirect(url_for('index'))
#     
#     session['current_exam_id'] = session_id
#     return render_template('manage_session.html', session=exam)


# @app.route('/api/session/<int:session_id>/packets')
# def get_session_packets(session_id):
#     """Get all packets for a session"""
#     packets = Packet.query.filter_by(exam_id=session_id).all()
#     return jsonify([{
#         'id': p.id,
#         'packet_number': p.packet_number,
#         'packet_id': p.packet_id
#     } for p in packets])


# REMOVED: Packet management routes (examiner-specific)
# @app.route('/api/packet/<int:packet_id>', methods=['DELETE'])
# @login_required
# def delete_packet(packet_id):
#     """Delete a packet and all its cases"""
#     # Verify user ownership
#     obj = verify_packet_ownership(delete_id)
#     if not obj:
#         return jsonify({"error": "Unauthorized"}), 403
#     
#     """Delete a packet and all its cases"""
#     packet = Packet.query.get(packet_id)
#     
#     if not packet:
#         return jsonify({'error': 'Packet not found'}), 404
#     
#     # Delete all cases in this packet
#     Case.query.filter_by(packet_id=packet_id).delete()
#     
#     db.session.delete(packet)
#     db.session.commit()
#     
#     return jsonify({'message': 'Packet deleted successfully'})


# @app.route('/api/packet/<int:packet_id>', methods=['PUT'])
# @login_required
# def update_packet(packet_id):
#     """Update a packet"""
#     # Verify user ownership
#     obj = verify_packet_ownership(delete_id)
#     if not obj:
#         return jsonify({"error": "Unauthorized"}), 403
#     
#     """Update a packet"""
#     packet = Packet.query.get(packet_id)
#     
#     if not packet:
#         return jsonify({'error': 'Packet not found'}), 404
#     
#     data = request.get_json()
#     
#     if 'packet_number' in data:
#         packet.packet_number = data['packet_number']
#     if 'packet_id' in data:
#         packet.packet_id = data['packet_id']
#     
#     db.session.commit()
#     
#     return jsonify({'message': 'Packet updated successfully'})


@app.route('/api/case/<int:case_id>', methods=['DELETE'])
@login_required
def delete_case(case_id):
    """Delete a case and all related data"""
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    try:
        # Clean up foreign key references that might prevent deletion
        
        # 1. Delete or update AiDiagnosisCache entries that reference this case as first_case_id
        from models import AiDiagnosisCache
        cache_entries = AiDiagnosisCache.query.filter_by(first_case_id=case_id).all()
        for cache_entry in cache_entries:
            db.session.delete(cache_entry)
        
        # 2. Update ImportedCaseStaging entries that reference this case as promoted_to_case_id
        from models import ImportedCaseStaging
        staging_entries = ImportedCaseStaging.query.filter_by(promoted_to_case_id=case_id).all()
        for staging_entry in staging_entries:
            staging_entry.promoted_to_case_id = None
            staging_entry.promoted_at = None
        
        # 3. Delete AiPrelimCaseData entries that reference this case
        from models import AiPrelimCaseData
        prelim_entries = AiPrelimCaseData.query.filter_by(case_id=case_id).all()
        for prelim_entry in prelim_entries:
            db.session.delete(prelim_entry)
        
        # 4. Delete CaseFlag entries that reference this case (NOT NULL constraint prevents cascade)
        from models import CaseFlag
        case_flags = CaseFlag.query.filter_by(case_id=case_id).all()
        for flag in case_flags:
            db.session.delete(flag)
        
        # 5. Clean up Cloudinary images from forum messages before cascade delete
        from models import ForumMessage
        forum_messages = ForumMessage.query.filter_by(case_id=case_id).all()
        for msg in forum_messages:
            if msg.image_public_id:
                try:
                    cloudinary.uploader.destroy(msg.image_public_id)
                except Exception as e:
                    logger.warning(f"Failed to delete Cloudinary image {msg.image_public_id}: {e}")
        
        # 6. Delete CaseReference, CaseReferenceImage, CaseImageStack, CaseImageAnnotation, UserQAProgress
        from models import CaseReference, CaseReferenceImage, CaseImageStack, CaseImageAnnotation, UserQAProgress, RevisionHistory
        CaseImageAnnotation.query.filter_by(case_id=case_id).delete()
        for stack in CaseImageStack.query.filter_by(case_id=case_id).all():
            db.session.delete(stack)
        CaseReferenceImage.query.filter_by(case_id=case_id).delete()
        CaseReference.query.filter_by(case_id=case_id).delete()
        UserQAProgress.query.filter_by(case_id=case_id).delete()
        RevisionHistory.query.filter_by(case_id=case_id).delete()

        # 7. Delete PeerReviewClaim entries for this case
        from models import PeerReviewClaim, ManualVerification, PeerReviewFlag
        PeerReviewClaim.query.filter_by(content_type='case', content_id=str(case_id)).delete()
        ManualVerification.query.filter_by(content_type='case', content_id=str(case_id)).delete()
        PeerReviewFlag.query.filter_by(content_type='case', content_id=str(case_id)).delete()

        # 9. Delete generic content_links for this case
        db.session.execute(
            content_links.delete().where(
                content_links.c.source_type == 'case',
                content_links.c.source_id == case_id
            )
        )

        # 10. Delete all association table links
        db.session.execute(case_algorithm_links.delete().where(case_algorithm_links.c.case_id == case_id))
        db.session.execute(case_template_links.delete().where(case_template_links.c.case_id == case_id))
        db.session.execute(case_pearl_links.delete().where(case_pearl_links.c.case_id == case_id))
        db.session.execute(case_learning_links.delete().where(case_learning_links.c.case_id == case_id))
        db.session.execute(case_calculator_links.delete().where(case_calculator_links.c.case_id == case_id))
        db.session.execute(case_reference_links.delete().where(case_reference_links.c.case_id == case_id))
        db.session.execute(related_cases.delete().where(
            db.or_(related_cases.c.case_id == case_id, related_cases.c.related_case_id == case_id)
        ))

        # 11. Delete the case (cascade will handle: Questions, Answers, Images, Notes, Highlights, AuditLogs, ViewLogs, ApprovalQueue, ForumMessages)
        db.session.delete(case)
        db.session.commit()
        
        return jsonify({'success': True, 'message': 'Case deleted successfully'})
    
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Failed to delete case: {str(e)}'}), 500


@app.route('/api/case/<int:case_id>/image', methods=['POST'])
@login_required
def upload_case_image(case_id):
    """Upload an image for a case - stores in Cloudinary"""
    import re
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    if not case:
        return jsonify({'error': 'Case not found'}), 404
    
    if 'image' not in request.files:
        return jsonify({'error': 'No image file provided'}), 400
    
    file = request.files['image']
    
    if file.filename == '':
        return jsonify({'error': 'No file selected'}), 400
    
    # Check file size (max 10MB)
    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    file.seek(0)
    
    if file_size > 10 * 1024 * 1024:  # 10MB
        return jsonify({'error': 'File size exceeds 10MB limit'}), 400
    
    # Check file type by extension
    allowed_types = {'image/jpeg', 'image/png', 'image/gif', 'image/webp'}
    file_type = mimetypes.guess_type(file.filename)[0]

    if file_type not in allowed_types:
        return jsonify({'error': 'Only image files (JPEG, PNG, GIF, WebP) are allowed'}), 400

    # Verify actual content matches claimed type (magic byte check)
    actual_type = _validate_image_magic(file, allowed_types)
    if not actual_type:
        return jsonify({'error': 'File content does not match an allowed image format'}), 400
    
    # Get description from form data
    description = request.form.get('description', '')
    
    try:
        # Strip EXIF metadata (GPS, device info) before upload
        file = _strip_exif(file)

        # Upload to Cloudinary
        upload_result = cloudinary.uploader.upload(
            file,
            folder='frcr_revision/frcr_cases',
            resource_type='image',
            transformation=[{'quality': 'auto', 'fetch_format': 'auto'}]
        )
        
        # Generate thumbnail URL
        thumbnail_url = cloudinary.CloudinaryImage(upload_result['public_id']).build_url(
            width=200, height=200, crop='fill', quality='auto'
        )
        
        case_image = CaseImage(
            case_id=case_id,
            image_url=upload_result['secure_url'],
            image_public_id=upload_result['public_id'],
            image_thumbnail_url=thumbnail_url,
            image_filename=re.sub(r'[^a-zA-Z0-9._-]', '_', os.path.basename(file.filename)) if file.filename else 'upload',
            image_type=file_type,
            image_description=description
        )
        
        db.session.add(case_image)
        db.session.commit()
        
        return jsonify({
            'image_id': case_image.id,
            'filename': case_image.image_filename,
            'image_url': case_image.image_url,
            'thumbnail_url': case_image.image_thumbnail_url,
            'message': 'Image uploaded successfully'
        })
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Upload error: {str(e)}'}), 500


@app.route('/api/case/<int:case_id>/image-url', methods=['POST'])
@login_required
def add_case_image_from_url(case_id):
    """Add a CaseImage from an external URL or from client-side Cloudinary upload.
    Used for Radiopaedia/CC-licensed URLs, or when frontend uploads directly to Cloudinary (avoids 413 on Vercel)."""
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403

    data = request.get_json() or {}
    image_url = (data.get("image_url") or "").strip()
    if not image_url:
        return jsonify({"error": "image_url is required"}), 400

    thumbnail_url = (data.get("thumbnail_url") or "").strip() or image_url
    description = (data.get("description") or "").strip()
    filename = (data.get("filename") or "").strip()
    if not filename:
        # Extract filename from URL
        from urllib.parse import urlparse
        path = urlparse(image_url).path
        filename = path.split("/")[-1] or "external_image.jpg"

    # Optional: for client-side Cloudinary uploads we store public_id so delete can remove from Cloudinary
    image_public_id = (data.get("image_public_id") or "").strip() or None
    image_type = (data.get("image_type") or "").strip() or "image/jpeg"

    case_image = CaseImage(
        case_id=case_id,
        image_url=image_url,
        image_public_id=image_public_id,
        image_thumbnail_url=thumbnail_url,
        image_filename=filename,
        image_type=image_type,
        image_description=description,
    )
    db.session.add(case_image)
    try:
        db.session.commit()
        return jsonify({
            "image_id": case_image.id,
            "filename": case_image.image_filename,
            "image_url": case_image.image_url,
            "thumbnail_url": case_image.image_thumbnail_url,
            "message": "Image added successfully",
        }), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


@app.route('/api/case/<int:case_id>/images')
@login_required
def get_case_images(case_id):
    """Get all images for a case - returns Cloudinary URLs or legacy fallback"""
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    images = CaseImage.query.filter_by(case_id=case_id).order_by(CaseImage.created_at).all()
    return jsonify([{
        'id': img.id,
        'filename': img.image_filename,
        'description': img.image_description if img.image_description else '',
        'created_at': img.created_at.strftime('%Y-%m-%d %H:%M:%S') if img.created_at else None,
        # Include Cloudinary URLs if available, else clients use /api/case-image/<id>
        'image_url': img.image_url,
        'thumbnail_url': img.image_thumbnail_url,
        'is_cloudinary': img.is_cloudinary
    } for img in images])


@app.route('/api/case-image/<int:image_id>')
@login_required
def get_case_image(image_id):
    """Retrieve a case image by ID - redirects to Cloudinary or serves legacy binary"""
    image = CaseImage.query.get(image_id)
    
    if not image:
        return jsonify({'error': 'Image not found'}), 404
    
    # If image is on Cloudinary, redirect to CDN
    if image.is_cloudinary and image.image_url:
        return redirect(image.image_url)
    
    # Legacy fallback: serve binary data from database
    if image.image_data:
        return send_file(
            BytesIO(image.image_data),
            mimetype=image.image_type,
            as_attachment=False,
            download_name=image.image_filename
        )
    
    return jsonify({'error': 'Image data not found'}), 404


@app.route('/api/case-image/<int:image_id>', methods=['DELETE'])
@login_required
def delete_case_image(image_id):
    """Delete a case image - cleans up Cloudinary if applicable"""
    # Verify user ownership of the case image
    image = CaseImage.query.get(image_id)
    if not image:
        return jsonify({"error": "Image not found"}), 404
    case = verify_case_ownership(image.case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    # Delete from Cloudinary if applicable
    if image.image_public_id:
        try:
            cloudinary.uploader.destroy(image.image_public_id)
        except Exception as e:
            logger.warning(f"Failed to delete Cloudinary image {image.image_public_id}: {e}")
    
    db.session.delete(image)
    db.session.commit()
    
    return jsonify({'message': 'Image deleted successfully'})


@app.route('/api/case-image/<int:image_id>/description', methods=['GET', 'PUT'])
def image_description(image_id):
    """Get or update image description"""
    image = CaseImage.query.get(image_id)
    
    if not image:
        return jsonify({'error': 'Image not found'}), 404
    
    # Handle GET request
    if request.method == 'GET':
        return jsonify({
            'image_id': image.id,
            'description': image.image_description or ''
        })
    
    # Handle PUT request - update image description
    try:
        import bleach
        data = request.get_json()
        description = data.get('description', '')
        # Sanitize HTML for image description
        allowed_tags = list(bleach.sanitizer.ALLOWED_TAGS) + [
            'p', 'br', 'span', 'div', 'ul', 'ol', 'li', 'table', 'thead', 'tbody', 'tr', 'th', 'td', 'strong', 'em', 'u', 'b', 'i', 'a'
        ]
        allowed_attributes = {
            '*': ['style', 'class'],
            'a': ['href', 'title', 'target', 'rel'],
            'td': ['colspan', 'rowspan'],
            'th': ['colspan', 'rowspan']
        }
        cleaned = bleach.clean(
            description,
            tags=allowed_tags,
            attributes=allowed_attributes,
            strip=True
        )
        image.image_description = cleaned
        db.session.commit()
        return jsonify({
            'image_id': image.id,
            'description': image.image_description,
            'message': 'Description updated successfully'
        })
    except Exception as e:
        db.session.rollback()
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Failed to update description: {str(e)}'}), 500




# REMOVED: Candidate management routes (examiner-specific)
# @app.route('/api/candidate/<int:candidate_id>', methods=['PUT'])
# @login_required
# def update_candidate(candidate_id):
#     """Update a candidate"""
#     # Verify user ownership
#     obj = verify_candidate_ownership(update_id)
#     if not obj:
#         return jsonify({"error": "Unauthorized"}), 403
#     
#     """Update a candidate"""
#     candidate = Candidate.query.get(candidate_id)
#     
#     if not candidate:
#         return jsonify({'error': 'Candidate not found'}), 404
#     
#     data = request.get_json()
#     
#     if 'candidate_name' in data:
#         candidate.candidate_name = data['candidate_name']
#     if 'candidate_number' in data:
#         candidate.candidate_number = data['candidate_number']
#     
#     db.session.commit()
#     
#     return jsonify({'message': 'Candidate updated successfully'})


# @app.route('/api/candidate/<int:candidate_id>', methods=['DELETE'])
# @login_required
# def delete_candidate(candidate_id):
#     """Delete a candidate"""
#     # Verify user ownership
#     obj = verify_candidate_ownership(update_id)
#     if not obj:
#         return jsonify({"error": "Unauthorized"}), 403
#     
#     """Delete a candidate"""
#     candidate = Candidate.query.get(candidate_id)
#     
#     if not candidate:
#         return jsonify({'error': 'Candidate not found'}), 404
#     
#     db.session.delete(candidate)
#     db.session.commit()
#     
#     return jsonify({'message': 'Candidate deleted successfully'})


# ==================== UTILITY FUNCTIONS ====================

import socket

def find_free_port(start_port=5000, max_tries=20):
    port = start_port
    for _ in range(max_tries):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(('127.0.0.1', port))
                return port
            except OSError:
                port += 1
    raise RuntimeError("No free port found.")


import sys

def show_macos_gatekeeper_popup():
    try:
        import tkinter as tk
        from tkinter import messagebox
        root = tk.Tk()
        root.withdraw()
        message = (
            "macOS Security Notice:\n\n"
            "If you see a message like:\n"
            "'FRCR_Examiner.app cannot be opened because it is from an unidentified developer.'\n\n"
            "This is normal for apps not downloaded from the App Store.\n\n"
            "How to open the app:\n"
            "1. Open Finder and locate FRCR_Examiner.app (in Applications or Downloads)\n"
            "2. Right-click (or Control-click) the app and select Open\n"
            "3. In the dialog, click Open again\n"
            "4. If you still can't open it, go to System Settings → Privacy & Security,\n"
            "   scroll to Security, click 'Allow Anyway', then try again.\n\n"
            "This only needs to be done the first time."
        )
        messagebox.showinfo("FRCR Examiner - macOS Info", message)
        root.destroy()
    except Exception:
        pass


# ==================== Question & Answer Management Endpoints ====================

@app.route('/api/case/<int:case_id>/questions', methods=['GET'])
@login_required
def get_case_questions(case_id):
    """Get all questions for a case"""
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    questions = Question.query.filter_by(case_id=case_id).order_by(Question.question_number).all()
    return jsonify([{
        'id': q.id,
        'number': q.question_number,
        'text': q.question_text
    } for q in questions])


@app.route('/api/case/<int:case_id>/answers', methods=['GET'])
@login_required
def get_case_answers(case_id):
    """Get all answers for a case"""
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    answers = Answer.query.filter_by(case_id=case_id).order_by(Answer.answer_number).all()
    return jsonify([{
        'id': a.id,
        'number': a.answer_number,
        'text': a.answer_text
    } for a in answers])


@app.route('/api/question/<int:question_id>', methods=['PUT'])
def update_question(question_id):
    """Update a single question's text"""
    question = Question.query.get(question_id)
    if not question:
        return jsonify({'error': 'Question not found'}), 404
    
    data = request.get_json()
    question.question_text = data.get('text', '').strip()
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Question updated'})


@app.route('/api/answer/<int:answer_id>', methods=['PUT'])
def update_answer(answer_id):
    """Update a single answer's text"""
    answer = Answer.query.get(answer_id)
    if not answer:
        return jsonify({'error': 'Answer not found'}), 404
    
    data = request.get_json()
    answer.answer_text = data.get('text', '').strip()
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Answer updated'})


@app.route('/api/case/<int:case_id>/qa-pairs', methods=['GET'])
@login_required
def get_case_qa_pairs(case_id):
    """Get Q&A pairs for a case"""
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    questions = Question.query.filter_by(case_id=case_id).order_by(Question.question_number).all()
    answers = Answer.query.filter_by(case_id=case_id).order_by(Answer.answer_number).all()
    
    pairs = []
    max_pairs = max(len(questions), len(answers))
    
    for i in range(max_pairs):
        pair = {
            'number': i + 1,
            'question': {
                'id': questions[i].id,
                'text': questions[i].question_text
            } if i < len(questions) else {'id': None, 'text': ''},
            'answer': {
                'id': answers[i].id,
                'text': answers[i].answer_text
            } if i < len(answers) else {'id': None, 'text': ''}
        }
        pairs.append(pair)
    
    return jsonify(pairs)


# ==================== SIMPLIFIED Q&A ENDPOINTS ====================

@app.route('/api/case/<int:case_id>/qa-pairs', methods=['PUT'])
@login_required
def update_case_qa_pairs(case_id):
    """Simplified endpoint to update all Q&A pairs for a case in one request"""
    # Verify user ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({"error": "Unauthorized"}), 403
    
    data = request.get_json()
    pairs = data.get('pairs', [])
    
    if not isinstance(pairs, list):
        return jsonify({'error': 'pairs must be an array'}), 400
    
    try:
        # Delete all existing Q&A pairs
        Question.query.filter_by(case_id=case_id).delete()
        Answer.query.filter_by(case_id=case_id).delete()
        
        # Create new pairs
        for index, pair in enumerate(pairs, start=1):
            question_text = (pair.get('question_text') or '').strip()
            answer_text = (pair.get('answer_text') or '').strip()
            
            # Only create if at least one has content
            if question_text or answer_text:
                if question_text:
                    question = Question(
                        case_id=case_id,
                        question_number=index,
                        question_text=question_text
                    )
                    db.session.add(question)
                
                if answer_text:
                    answer = Answer(
                        case_id=case_id,
                        answer_number=index,
                        answer_text=answer_text
                    )
                    db.session.add(answer)
        
        db.session.commit()
        return jsonify({'success': True, 'message': f'Updated {len(pairs)} Q&A pairs'})
    
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


# ==================== RELATED CASES API ====================

@app.route('/api/case/<int:case_id>/related', methods=['GET'])
@login_required
def get_related_cases(case_id):
    """Get all linked content for a case: cases, calculators, and references"""
    from models import related_cases as related_cases_table, case_calculator_links, case_reference_links, TNMCalculatorContent, CaseReference
    Case.query.get_or_404(case_id)

    items = []

    # 1) Case-to-case links
    rows = db.session.execute(
        db.select(
            related_cases_table.c.related_case_id,
            related_cases_table.c.relation_type
        ).where(related_cases_table.c.case_id == case_id)
    ).all()
    for row in rows:
        rc = Case.query.get(row.related_case_id)
        if rc:
            items.append({
                'id': rc.id,
                'link_type': 'case',
                'case_number': rc.case_number,
                'diagnosis': rc.diagnosis,
                'body_part': rc.body_part.value if rc.body_part else None,
                'calculator_slug': rc.calculator_slug,
                'relation_type': row.relation_type or 'related',
                'url': f'/view-case/{rc.id}'
            })

    # 2) Case-to-calculator links
    calc_rows = db.session.execute(
        db.select(case_calculator_links.c.calculator_id).where(
            case_calculator_links.c.case_id == case_id
        )
    ).all()
    for crow in calc_rows:
        calc = TNMCalculatorContent.query.get(crow.calculator_id)
        if calc:
            items.append({
                'id': calc.id,
                'link_type': 'calculator',
                'slug': calc.slug,
                'cancer_name': calc.cancer_name,
                'body_section': calc.body_section,
                'url': f'/tnm-calculator/{calc.slug}'
            })

    # 3) Case-to-reference links
    ref_rows = db.session.execute(
        db.select(case_reference_links.c.reference_id).where(
            case_reference_links.c.case_id == case_id
        )
    ).all()
    for rrow in ref_rows:
        ref = CaseReference.query.get(rrow.reference_id)
        if ref:
            items.append({
                'id': ref.id,
                'link_type': 'reference',
                'title': ref.title,
                'ref_url': ref.url,
                'journal': ref.journal,
                'year': ref.year,
                'source_case_number': None
            })
            # Try to get source case number for display
            source_case = Case.query.get(ref.case_id)
            if source_case:
                items[-1]['source_case_number'] = source_case.case_number

    # 4) Case-to-algorithm links
    algo_rows = db.session.execute(
        db.select(case_algorithm_links.c.algorithm_id).where(
            case_algorithm_links.c.case_id == case_id
        )
    ).all()
    for arow in algo_rows:
        algo = ReportingAlgorithm.query.get(arow.algorithm_id)
        if algo:
            items.append({
                'id': algo.id,
                'link_type': 'reporting_algorithm',
                'title': algo.title,
                'slug': algo.slug,
                'category': algo.category,
                'body_section': algo.body_section,
                'url': f'/reporting-template/{algo.slug}'
            })

    # 5) Case-to-template links
    tmpl_rows = db.session.execute(
        db.select(case_template_links.c.template_id).where(
            case_template_links.c.case_id == case_id
        )
    ).all()
    for trow in tmpl_rows:
        tmpl = RadiologyTemplate.query.get(trow.template_id)
        if tmpl:
            items.append({
                'id': tmpl.id,
                'link_type': 'radiology_template',
                'title': tmpl.title,
                'slug': tmpl.slug,
                'category': tmpl.category,
                'body_section': tmpl.body_section,
            })

    # 6) Case-to-pearl links
    pearl_rows = db.session.execute(
        db.select(case_pearl_links.c.pearl_id).where(
            case_pearl_links.c.case_id == case_id
        )
    ).all()
    for prow in pearl_rows:
        pearl = RadiologyPearl.query.get(prow.pearl_id)
        if pearl:
            _plain_pearl = _re.sub(r'<[^>]+>', '', pearl.pearl_text or '')
            items.append({
                'id': pearl.id,
                'link_type': 'pearl',
                'title': _plain_pearl[:120] + '...' if len(_plain_pearl) > 120 else _plain_pearl,
                'body_section': pearl.body_section,
                'is_verified': pearl.is_verified,
            })

    # 7) Generic content links (radiology tools, imaging protocols, etc.)
    from models import content_links, IncidentalFindingCalculator, ImagingProtocol
    cl_rows = db.session.execute(
        db.select(content_links.c.target_type, content_links.c.target_id).where(
            content_links.c.source_type == 'case',
            content_links.c.source_id == case_id
        )
    ).all()
    for clrow in cl_rows:
        if clrow.target_type == 'radiology_tool':
            tool = IncidentalFindingCalculator.query.get(clrow.target_id)
            if tool:
                items.append({
                    'id': tool.id, 'link_type': 'radiology_tool',
                    'title': tool.finding_name, 'slug': tool.slug,
                    'body_section': tool.body_section,
                    'url': f'/incidental-findings/{tool.slug}'
                })
        elif clrow.target_type == 'imaging_protocol':
            proto = ImagingProtocol.query.get(clrow.target_id)
            if proto:
                items.append({
                    'id': proto.id, 'link_type': 'imaging_protocol',
                    'title': proto.title, 'slug': proto.slug,
                    'modality': proto.modality, 'body_section': proto.body_section,
                })

    # 8) Case-to-learning-question links
    from models import LearningQuestion
    lq_rows = db.session.execute(
        db.select(case_learning_links.c.learning_question_id).where(
            case_learning_links.c.case_id == case_id
        )
    ).all()
    for lrow in lq_rows:
        lq = LearningQuestion.query.get(lrow.learning_question_id)
        if lq:
            route = 'sba' if lq.question_type == 'sba' else 'viva'
            items.append({
                'id': lq.id,
                'link_type': 'learning',
                'title': lq.title[:120] + '...' if len(lq.title or '') > 120 else lq.title,
                'question_type': lq.question_type,
                'body_section': lq.body_section,
                'url': f'/learn/{route}/{lq.id}'
            })

    return jsonify(items)


@app.route('/api/pearl/<int:pearl_id>/linked-cases', methods=['GET'])
@login_required
def get_pearl_linked_cases(pearl_id):
    """Get all cases linked to a radiology pearl (reverse lookup)."""
    from models import case_pearl_links
    RadiologyPearl.query.get_or_404(pearl_id)

    rows = db.session.execute(
        db.select(case_pearl_links.c.case_id).where(
            case_pearl_links.c.pearl_id == pearl_id
        )
    ).all()

    cases = []
    for row in rows:
        c = Case.query.get(row.case_id)
        if c:
            cases.append({
                'id': c.id,
                'case_number': c.case_number,
                'diagnosis': c.diagnosis[:120] + '...' if len(c.diagnosis or '') > 120 else c.diagnosis,
                'body_part': c.body_part.value if c.body_part else None,
                'status': c.status.value if c.status else None,
                'url': f'/view-case/{c.id}',
            })
    return jsonify(cases)


@app.route('/api/algorithm/<int:algorithm_id>/linked-cases', methods=['GET'])
@login_required
def get_algorithm_linked_cases(algorithm_id):
    """Get all cases linked to a reporting algorithm / anatomy snippet (reverse lookup)."""
    from models import case_algorithm_links
    ReportingAlgorithm.query.get_or_404(algorithm_id)

    rows = db.session.execute(
        db.select(case_algorithm_links.c.case_id).where(
            case_algorithm_links.c.algorithm_id == algorithm_id
        )
    ).all()

    cases = []
    for row in rows:
        c = Case.query.get(row.case_id)
        if c:
            cases.append({
                'id': c.id,
                'case_number': c.case_number,
                'diagnosis': c.diagnosis[:120] + '...' if len(c.diagnosis or '') > 120 else c.diagnosis,
                'body_part': c.body_part.value if c.body_part else None,
                'status': c.status.value if c.status else None,
                'url': f'/view-case/{c.id}',
            })
    return jsonify(cases)


# ==================== UNIVERSAL CONTENT LINKING API ====================
_VALID_CONTENT_TYPES = ('case', 'pearl', 'algorithm', 'template', 'calculator')

def _resolve_content_item(ctype, cid):
    """Resolve a content type + id to a display dict, or None if not found."""
    if ctype == 'case':
        c = Case.query.get(cid)
        if not c:
            return None
        return {
            'link_type': 'case', 'id': c.id,
            'title': f'{c.case_number} — {(c.diagnosis or "")[:80]}',
            'subtitle': c.body_part.value if c.body_part else '',
            'icon': 'fa-file-medical', 'color': '#5E899E',
            'url': f'/view-case/{c.id}',
        }
    elif ctype == 'pearl':
        p = RadiologyPearl.query.get(cid)
        if not p:
            return None
        import re
        plain = re.sub(r'<[^>]+>', '', p.pearl_text or '')[:100]
        return {
            'link_type': 'pearl', 'id': p.id,
            'title': plain + ('...' if len(re.sub(r'<[^>]+>', '', p.pearl_text or '')) > 100 else ''),
            'subtitle': ' | '.join(filter(None, [p.body_section, p.modality])),
            'icon': 'fa-gem', 'color': '#6b46c1',
            'url': None,
        }
    elif ctype == 'algorithm':
        a = ReportingAlgorithm.query.get(cid)
        if not a:
            return None
        slug_prefix = 'anatomy-snippets' if a.origin == 'anatomy_cache' else 'reporting-algorithms'
        return {
            'link_type': 'algorithm', 'id': a.id,
            'title': a.title or '',
            'subtitle': ' | '.join(filter(None, [a.body_section, a.origin])),
            'icon': 'fa-bone', 'color': '#6f42c1',
            'url': f'/{slug_prefix}/{a.slug}' if a.slug else None,
        }
    elif ctype == 'template':
        t = RadiologyTemplate.query.get(cid)
        if not t:
            return None
        return {
            'link_type': 'template', 'id': t.id,
            'title': t.title or '',
            'subtitle': ' | '.join(filter(None, [t.body_section, t.modality])),
            'icon': 'fa-file-alt', 'color': '#17a2b8',
            'url': f'/radiology-templates/{t.slug}' if t.slug else None,
        }
    elif ctype == 'calculator':
        c = TNMCalculatorContent.query.get(cid)
        if not c:
            return None
        return {
            'link_type': 'calculator', 'id': c.id,
            'title': c.cancer_name or c.slug or '',
            'subtitle': c.body_section or '',
            'icon': 'fa-sitemap', 'color': '#e96304',
            'url': f'/tnm-calculator/{c.slug}' if c.slug else None,
        }
    return None


def _canonical_link(stype, sid, ttype, tid):
    """Return (source_type, source_id, target_type, target_id) in canonical order.
    Alphabetical by type; for same type, lower id first."""
    if stype > ttype or (stype == ttype and sid > tid):
        return ttype, tid, stype, sid
    return stype, sid, ttype, tid


@app.route('/api/content/<content_type>/<int:content_id>/links', methods=['GET'])
@login_required
def get_content_links(content_type, content_id):
    """Get all linked content for any item, merging legacy tables + content_links."""
    if content_type not in _VALID_CONTENT_TYPES:
        return jsonify({'error': 'Invalid content type'}), 400

    # Verify item exists
    if _resolve_content_item(content_type, content_id) is None:
        return jsonify({'error': 'Item not found'}), 404

    seen = set()  # (type, id) to deduplicate
    items = []

    def _add(ctype, cid):
        if (ctype, cid) in seen:
            return
        seen.add((ctype, cid))
        resolved = _resolve_content_item(ctype, cid)
        if resolved:
            items.append(resolved)

    # 1. Query content_links in both directions
    rows = db.session.execute(
        db.select(
            content_links.c.source_type, content_links.c.source_id,
            content_links.c.target_type, content_links.c.target_id
        ).where(
            db.or_(
                db.and_(content_links.c.source_type == content_type, content_links.c.source_id == content_id),
                db.and_(content_links.c.target_type == content_type, content_links.c.target_id == content_id),
            )
        )
    ).all()
    for row in rows:
        # Resolve the OTHER side of the link
        if row.source_type == content_type and row.source_id == content_id:
            _add(row.target_type, row.target_id)
        else:
            _add(row.source_type, row.source_id)

    # 2. Merge legacy case link tables
    if content_type == 'pearl':
        legacy_rows = db.session.execute(
            db.select(case_pearl_links.c.case_id).where(case_pearl_links.c.pearl_id == content_id)
        ).all()
        for r in legacy_rows:
            _add('case', r.case_id)
    elif content_type == 'algorithm':
        legacy_rows = db.session.execute(
            db.select(case_algorithm_links.c.case_id).where(case_algorithm_links.c.algorithm_id == content_id)
        ).all()
        for r in legacy_rows:
            _add('case', r.case_id)
    elif content_type == 'template':
        legacy_rows = db.session.execute(
            db.select(case_template_links.c.case_id).where(case_template_links.c.template_id == content_id)
        ).all()
        for r in legacy_rows:
            _add('case', r.case_id)
    elif content_type == 'calculator':
        legacy_rows = db.session.execute(
            db.select(case_calculator_links.c.case_id).where(case_calculator_links.c.calculator_id == content_id)
        ).all()
        for r in legacy_rows:
            _add('case', r.case_id)
    elif content_type == 'case':
        # Case → pearls
        pearl_rows = db.session.execute(
            db.select(case_pearl_links.c.pearl_id).where(case_pearl_links.c.case_id == content_id)
        ).all()
        for r in pearl_rows:
            _add('pearl', r.pearl_id)
        # Case → algorithms
        algo_rows = db.session.execute(
            db.select(case_algorithm_links.c.algorithm_id).where(case_algorithm_links.c.case_id == content_id)
        ).all()
        for r in algo_rows:
            _add('algorithm', r.algorithm_id)
        # Case → templates
        tmpl_rows = db.session.execute(
            db.select(case_template_links.c.template_id).where(case_template_links.c.case_id == content_id)
        ).all()
        for r in tmpl_rows:
            _add('template', r.template_id)
        # Case → calculators
        calc_rows = db.session.execute(
            db.select(case_calculator_links.c.calculator_id).where(case_calculator_links.c.case_id == content_id)
        ).all()
        for r in calc_rows:
            _add('calculator', r.calculator_id)

    return jsonify(items)


@app.route('/api/content/<content_type>/<int:content_id>/links', methods=['POST'])
@login_required
def add_content_link(content_type, content_id):
    """Create a link between two content items. Auto cross-links via bidirectional query."""
    if content_type not in _VALID_CONTENT_TYPES:
        return jsonify({'error': 'Invalid content type'}), 400

    data = request.get_json()
    target_type = data.get('target_type', '').strip()
    target_id = data.get('target_id')

    if target_type not in _VALID_CONTENT_TYPES or not target_id:
        return jsonify({'error': 'target_type and target_id required'}), 400
    target_id = int(target_id)

    # Prevent self-links
    if content_type == target_type and content_id == target_id:
        return jsonify({'error': 'Cannot link an item to itself'}), 400

    # Verify both exist
    if _resolve_content_item(content_type, content_id) is None:
        return jsonify({'error': 'Source item not found'}), 404
    target_resolved = _resolve_content_item(target_type, target_id)
    if target_resolved is None:
        return jsonify({'error': 'Target item not found'}), 404

    # Route case links to legacy tables for backward compat
    case_side = None
    other_type = None
    other_id = None
    if content_type == 'case':
        case_side = content_id
        other_type, other_id = target_type, target_id
    elif target_type == 'case':
        case_side = target_id
        other_type, other_id = content_type, content_id

    if case_side is not None:
        if other_type == 'pearl':
            # Check duplicate in legacy table
            exists = db.session.execute(
                db.select(case_pearl_links.c.id).where(
                    case_pearl_links.c.case_id == case_side,
                    case_pearl_links.c.pearl_id == other_id,
                )
            ).first()
            if exists:
                return jsonify({'error': 'Already linked'}), 400
            db.session.execute(case_pearl_links.insert().values(
                case_id=case_side, pearl_id=other_id,
                created_by_user_id=current_user.id,
            ))
            db.session.commit()
            return jsonify(target_resolved)
        elif other_type == 'algorithm':
            exists = db.session.execute(
                db.select(case_algorithm_links.c.id).where(
                    case_algorithm_links.c.case_id == case_side,
                    case_algorithm_links.c.algorithm_id == other_id,
                )
            ).first()
            if exists:
                return jsonify({'error': 'Already linked'}), 400
            db.session.execute(case_algorithm_links.insert().values(
                case_id=case_side, algorithm_id=other_id,
                created_by_user_id=current_user.id,
            ))
            db.session.commit()
            return jsonify(target_resolved)
        elif other_type == 'template':
            exists = db.session.execute(
                db.select(case_template_links.c.id).where(
                    case_template_links.c.case_id == case_side,
                    case_template_links.c.template_id == other_id,
                )
            ).first()
            if exists:
                return jsonify({'error': 'Already linked'}), 400
            db.session.execute(case_template_links.insert().values(
                case_id=case_side, template_id=other_id,
                created_by_user_id=current_user.id,
            ))
            db.session.commit()
            return jsonify(target_resolved)
        elif other_type == 'calculator':
            exists = db.session.execute(
                db.select(case_calculator_links.c.id).where(
                    case_calculator_links.c.case_id == case_side,
                    case_calculator_links.c.calculator_id == other_id,
                )
            ).first()
            if exists:
                return jsonify({'error': 'Already linked'}), 400
            db.session.execute(case_calculator_links.insert().values(
                case_id=case_side, calculator_id=other_id,
                created_by_user_id=current_user.id,
            ))
            db.session.commit()
            return jsonify(target_resolved)

    # Non-case link → content_links table (canonical order)
    s_type, s_id, t_type, t_id = _canonical_link(content_type, content_id, target_type, target_id)

    exists = db.session.execute(
        db.select(content_links.c.id).where(
            content_links.c.source_type == s_type,
            content_links.c.source_id == s_id,
            content_links.c.target_type == t_type,
            content_links.c.target_id == t_id,
        )
    ).first()
    if exists:
        return jsonify({'error': 'Already linked'}), 400

    db.session.execute(content_links.insert().values(
        source_type=s_type, source_id=s_id,
        target_type=t_type, target_id=t_id,
        created_by_user_id=current_user.id,
    ))
    db.session.commit()
    return jsonify(target_resolved)


@app.route('/api/content/<content_type>/<int:content_id>/links', methods=['DELETE'])
@login_required
def delete_content_link(content_type, content_id):
    """Remove a link between two content items. Admin only."""
    from models import UserRole
    if current_user.role not in [UserRole.ADMIN, UserRole.CONTENT_MANAGER]:
        return jsonify({'error': 'Admin access required'}), 403

    if content_type not in _VALID_CONTENT_TYPES:
        return jsonify({'error': 'Invalid content type'}), 400

    data = request.get_json() or {}
    target_type = data.get('target_type') or request.args.get('target_type', '').strip()
    target_id = data.get('target_id') or request.args.get('target_id', type=int)

    if not target_type or not target_id:
        return jsonify({'error': 'target_type and target_id required'}), 400
    target_id = int(target_id)

    deleted = False

    # Try legacy tables first if case involved
    case_side = None
    other_type = None
    other_id = None
    if content_type == 'case':
        case_side = content_id
        other_type, other_id = target_type, target_id
    elif target_type == 'case':
        case_side = target_id
        other_type, other_id = content_type, content_id

    if case_side is not None:
        if other_type == 'pearl':
            db.session.execute(
                case_pearl_links.delete().where(
                    case_pearl_links.c.case_id == case_side,
                    case_pearl_links.c.pearl_id == other_id,
                )
            )
            deleted = True
        elif other_type == 'algorithm':
            db.session.execute(
                case_algorithm_links.delete().where(
                    case_algorithm_links.c.case_id == case_side,
                    case_algorithm_links.c.algorithm_id == other_id,
                )
            )
            deleted = True
        elif other_type == 'template':
            db.session.execute(
                case_template_links.delete().where(
                    case_template_links.c.case_id == case_side,
                    case_template_links.c.template_id == other_id,
                )
            )
            deleted = True
        elif other_type == 'calculator':
            db.session.execute(
                case_calculator_links.delete().where(
                    case_calculator_links.c.case_id == case_side,
                    case_calculator_links.c.calculator_id == other_id,
                )
            )
            deleted = True

    # Also try content_links (canonical order)
    s_type, s_id, t_type, t_id = _canonical_link(content_type, content_id, target_type, target_id)
    db.session.execute(
        content_links.delete().where(
            content_links.c.source_type == s_type,
            content_links.c.source_id == s_id,
            content_links.c.target_type == t_type,
            content_links.c.target_id == t_id,
        )
    )
    deleted = True

    db.session.commit()
    return jsonify({'success': True})


@app.route('/api/content/search', methods=['GET'])
@login_required
def search_content_universal():
    """Unified search across all content types for the linking UI."""
    query = request.args.get('q', '').strip()
    search_type = request.args.get('type', 'all').strip()
    exclude_type = request.args.get('exclude_type', '').strip()
    exclude_id = request.args.get('exclude_id', type=int)
    limit = request.args.get('limit', 15, type=int)

    if len(query) < 2:
        return jsonify([])

    results = []
    import re as _re

    def _search_cases(per_limit):
        cases = Case.query.filter(
            db.or_(Case.diagnosis.ilike(f'%{query}%'), Case.case_number.ilike(f'%{query}%'))
        ).limit(per_limit).all()
        for c in cases:
            if exclude_type == 'case' and exclude_id == c.id:
                continue
            results.append({
                'link_type': 'case', 'id': c.id,
                'title': f'{c.case_number} — {(c.diagnosis or "")[:80]}',
                'subtitle': c.body_part.value if c.body_part else '',
                'icon': 'fa-file-medical', 'color': '#5E899E',
                'badge': 'Case',
            })

    def _search_pearls(per_limit):
        pearls = RadiologyPearl.query.filter(
            db.or_(
                RadiologyPearl.pearl_text.ilike(f'%{query}%'),
                RadiologyPearl.tags.ilike(f'%{query}%'),
                RadiologyPearl.body_section.ilike(f'%{query}%'),
            )
        ).limit(per_limit).all()
        for p in pearls:
            if exclude_type == 'pearl' and exclude_id == p.id:
                continue
            plain = _re.sub(r'<[^>]+>', '', p.pearl_text or '')[:100]
            results.append({
                'link_type': 'pearl', 'id': p.id,
                'title': plain + ('...' if len(_re.sub(r'<[^>]+>', '', p.pearl_text or '')) > 100 else ''),
                'subtitle': ' | '.join(filter(None, [p.body_section, p.modality])),
                'icon': 'fa-gem', 'color': '#6b46c1',
                'badge': 'Pearl',
            })

    def _search_algorithms(per_limit):
        algos = ReportingAlgorithm.query.filter(
            ReportingAlgorithm.is_available == True,
            db.or_(
                ReportingAlgorithm.title.ilike(f'%{query}%'),
                ReportingAlgorithm.keywords.ilike(f'%{query}%'),
                ReportingAlgorithm.body_section.ilike(f'%{query}%'),
            )
        ).limit(per_limit).all()
        for a in algos:
            if exclude_type == 'algorithm' and exclude_id == a.id:
                continue
            is_anatomy = (a.category == 'anatomy')
            results.append({
                'link_type': 'algorithm', 'id': a.id,
                'title': a.title or '',
                'subtitle': ' | '.join(filter(None, [a.body_section, a.origin])),
                'icon': 'fa-bone' if is_anatomy else 'fa-sitemap',
                'color': '#0d6efd' if is_anatomy else '#5E899E',
                'badge': 'Anatomy' if is_anatomy else 'Algorithm',
            })

    if search_type == 'all':
        per_limit = min(limit, 5)
        _search_cases(per_limit)
        _search_pearls(per_limit)
        _search_algorithms(per_limit)
    elif search_type == 'case':
        _search_cases(limit)
    elif search_type == 'pearl':
        _search_pearls(limit)
    elif search_type == 'algorithm':
        _search_algorithms(limit)

    return jsonify(results[:limit])


@app.route('/api/case/<int:case_id>/related', methods=['POST'])
@login_required
def add_related_case(case_id):
    """Add a linked item (case, calculator, or reference) to a case - all authenticated users can add"""
    from models import (related_cases, case_calculator_links, case_reference_links,
                        case_learning_links, content_links,
                        TNMCalculatorContent, CaseReference, IncidentalFindingCalculator, ImagingProtocol)

    case = Case.query.get_or_404(case_id)
    data = request.get_json()
    link_type = data.get('link_type', 'case')

    if link_type == 'calculator':
        calculator_id = data.get('calculator_id')
        if not calculator_id:
            return jsonify({'error': 'calculator_id required'}), 400
        calc = TNMCalculatorContent.query.get(calculator_id)
        if not calc:
            return jsonify({'error': 'Calculator not found'}), 404
        existing = db.session.execute(
            db.select(case_calculator_links).where(
                case_calculator_links.c.case_id == case_id,
                case_calculator_links.c.calculator_id == calculator_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Calculator already linked'}), 400
        db.session.execute(case_calculator_links.insert().values(
            case_id=case_id, calculator_id=calculator_id, created_by_user_id=current_user.id
        ))
        db.session.commit()
        return jsonify({'success': True, 'message': 'Calculator linked', 'item': {
            'id': calc.id, 'link_type': 'calculator', 'slug': calc.slug,
            'cancer_name': calc.cancer_name, 'body_section': calc.body_section,
            'url': f'/tnm-calculator/{calc.slug}'
        }})

    elif link_type == 'reference':
        reference_id = data.get('reference_id')
        if not reference_id:
            return jsonify({'error': 'reference_id required'}), 400
        ref = CaseReference.query.get(reference_id)
        if not ref:
            return jsonify({'error': 'Reference not found'}), 404
        existing = db.session.execute(
            db.select(case_reference_links).where(
                case_reference_links.c.case_id == case_id,
                case_reference_links.c.reference_id == reference_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Reference already linked'}), 400
        db.session.execute(case_reference_links.insert().values(
            case_id=case_id, reference_id=reference_id, created_by_user_id=current_user.id
        ))
        db.session.commit()
        return jsonify({'success': True, 'message': 'Reference linked', 'item': {
            'id': ref.id, 'link_type': 'reference', 'title': ref.title,
            'ref_url': ref.url, 'journal': ref.journal, 'year': ref.year
        }})

    elif link_type == 'reporting_algorithm':
        algorithm_id = data.get('algorithm_id')
        if not algorithm_id:
            return jsonify({'error': 'algorithm_id required'}), 400
        algo = ReportingAlgorithm.query.get(algorithm_id)
        if not algo:
            return jsonify({'error': 'Algorithm not found'}), 404
        existing = db.session.execute(
            db.select(case_algorithm_links).where(
                case_algorithm_links.c.case_id == case_id,
                case_algorithm_links.c.algorithm_id == algorithm_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Algorithm already linked'}), 400
        db.session.execute(case_algorithm_links.insert().values(
            case_id=case_id, algorithm_id=algorithm_id, created_by_user_id=current_user.id
        ))
        db.session.commit()
        return jsonify({'success': True, 'message': 'Algorithm linked', 'item': {
            'id': algo.id, 'link_type': 'reporting_algorithm', 'title': algo.title,
            'slug': algo.slug, 'category': algo.category, 'body_section': algo.body_section,
            'url': f'/reporting-template/{algo.slug}'
        }})

    elif link_type == 'radiology_template':
        template_id = data.get('template_id')
        if not template_id:
            return jsonify({'error': 'template_id required'}), 400
        tmpl = RadiologyTemplate.query.get(template_id)
        if not tmpl:
            return jsonify({'error': 'Template not found'}), 404
        existing = db.session.execute(
            db.select(case_template_links).where(
                case_template_links.c.case_id == case_id,
                case_template_links.c.template_id == template_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Template already linked'}), 400
        db.session.execute(case_template_links.insert().values(
            case_id=case_id, template_id=template_id, created_by_user_id=current_user.id
        ))
        db.session.commit()
        return jsonify({'success': True, 'message': 'Template linked', 'item': {
            'id': tmpl.id, 'link_type': 'radiology_template', 'title': tmpl.title,
            'slug': tmpl.slug, 'category': tmpl.category, 'body_section': tmpl.body_section,
        }})

    elif link_type == 'pearl':
        pearl_id = data.get('pearl_id')
        if not pearl_id:
            return jsonify({'error': 'pearl_id required'}), 400
        pearl = RadiologyPearl.query.get(pearl_id)
        if not pearl:
            return jsonify({'error': 'Pearl not found'}), 404
        existing = db.session.execute(
            db.select(case_pearl_links).where(
                case_pearl_links.c.case_id == case_id,
                case_pearl_links.c.pearl_id == pearl_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Pearl already linked'}), 400
        db.session.execute(case_pearl_links.insert().values(
            case_id=case_id, pearl_id=pearl_id, created_by_user_id=current_user.id
        ))
        db.session.commit()
        _plain_pearl = _re.sub(r'<[^>]+>', '', pearl.pearl_text or '')
        return jsonify({'success': True, 'message': 'Pearl linked', 'item': {
            'id': pearl.id, 'link_type': 'pearl',
            'title': _plain_pearl[:120] + '...' if len(_plain_pearl) > 120 else _plain_pearl,
            'body_section': pearl.body_section,
        }})

    elif link_type == 'learning':
        from models import LearningQuestion
        learning_id = data.get('learning_id')
        if not learning_id:
            return jsonify({'error': 'learning_id required'}), 400
        lq = LearningQuestion.query.get(learning_id)
        if not lq:
            return jsonify({'error': 'Learning question not found'}), 404
        existing = db.session.execute(
            db.select(case_learning_links).where(
                case_learning_links.c.case_id == case_id,
                case_learning_links.c.learning_question_id == learning_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Learning question already linked'}), 400
        db.session.execute(case_learning_links.insert().values(
            case_id=case_id, learning_question_id=learning_id, created_by_user_id=current_user.id
        ))
        db.session.commit()
        route = 'sba' if lq.question_type == 'sba' else 'viva'
        return jsonify({'success': True, 'message': 'Learning question linked', 'item': {
            'id': lq.id, 'link_type': 'learning',
            'title': lq.title[:120] + '...' if len(lq.title or '') > 120 else lq.title,
            'question_type': lq.question_type,
            'body_section': lq.body_section,
            'url': f'/learn/{route}/{lq.id}'
        }})

    elif link_type in ('radiology_tool', 'imaging_protocol'):
        # Generic content links via content_links table
        target_id = data.get('target_id')
        if not target_id:
            return jsonify({'error': 'target_id required'}), 400
        # Validate target exists
        if link_type == 'radiology_tool':
            target = IncidentalFindingCalculator.query.get(target_id)
            if not target:
                return jsonify({'error': 'Radiology tool not found'}), 404
            item_data = {'id': target.id, 'link_type': link_type, 'title': target.finding_name,
                         'slug': target.slug, 'body_section': target.body_section,
                         'url': f'/incidental-findings/{target.slug}'}
        else:
            target = ImagingProtocol.query.get(target_id)
            if not target:
                return jsonify({'error': 'Protocol not found'}), 404
            item_data = {'id': target.id, 'link_type': link_type, 'title': target.title,
                         'slug': target.slug, 'modality': target.modality,
                         'body_section': target.body_section}
        existing = db.session.execute(
            db.select(content_links).where(
                content_links.c.source_type == 'case',
                content_links.c.source_id == case_id,
                content_links.c.target_type == link_type,
                content_links.c.target_id == target_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Already linked'}), 400
        db.session.execute(content_links.insert().values(
            source_type='case', source_id=case_id,
            target_type=link_type, target_id=target_id,
            created_by_user_id=current_user.id
        ))
        db.session.commit()
        return jsonify({'success': True, 'message': f'{link_type} linked', 'item': item_data})

    else:
        # Default: case-to-case link
        related_case_id = data.get('related_case_id')
        relation_type = data.get('relation_type', 'related')
        if not related_case_id:
            return jsonify({'error': 'related_case_id required'}), 400
        if related_case_id == case_id:
            return jsonify({'error': 'Cannot relate a case to itself'}), 400
        related_case = Case.query.get(related_case_id)
        if not related_case:
            return jsonify({'error': 'Related case not found'}), 404
        existing = db.session.execute(
            db.select(related_cases).where(
                related_cases.c.case_id == case_id,
                related_cases.c.related_case_id == related_case_id
            )
        ).first()
        if existing:
            return jsonify({'error': 'Cases are already related'}), 400
        db.session.execute(related_cases.insert().values(
            case_id=case_id, related_case_id=related_case_id, relation_type=relation_type
        ))
        db.session.commit()
        return jsonify({'success': True, 'message': 'Related case added', 'item': {
            'id': related_case.id, 'link_type': 'case', 'case_number': related_case.case_number,
            'diagnosis': related_case.diagnosis, 'relation_type': relation_type,
            'url': f'/view-case/{related_case.id}'
        }})


@app.route('/api/case/<int:case_id>/related/<int:linked_id>', methods=['DELETE'])
@login_required
def remove_related_case(case_id, linked_id):
    """Remove a linked item (case, calculator, or reference) from a case"""
    from models import related_cases, case_calculator_links, case_reference_links

    # Admin/Content Manager only
    if current_user.role not in [UserRole.ADMIN, UserRole.CONTENT_MANAGER]:
        return jsonify({'error': 'Unauthorized'}), 403

    link_type = request.args.get('link_type', 'case')

    if link_type == 'calculator':
        db.session.execute(
            case_calculator_links.delete().where(
                case_calculator_links.c.case_id == case_id,
                case_calculator_links.c.calculator_id == linked_id
            )
        )
    elif link_type == 'reference':
        db.session.execute(
            case_reference_links.delete().where(
                case_reference_links.c.case_id == case_id,
                case_reference_links.c.reference_id == linked_id
            )
        )
    elif link_type == 'reporting_algorithm':
        db.session.execute(
            case_algorithm_links.delete().where(
                case_algorithm_links.c.case_id == case_id,
                case_algorithm_links.c.algorithm_id == linked_id
            )
        )
    elif link_type == 'radiology_template':
        db.session.execute(
            case_template_links.delete().where(
                case_template_links.c.case_id == case_id,
                case_template_links.c.template_id == linked_id
            )
        )
    elif link_type == 'pearl':
        db.session.execute(
            case_pearl_links.delete().where(
                case_pearl_links.c.case_id == case_id,
                case_pearl_links.c.pearl_id == linked_id
            )
        )
    elif link_type == 'learning':
        db.session.execute(
            case_learning_links.delete().where(
                case_learning_links.c.case_id == case_id,
                case_learning_links.c.learning_question_id == linked_id
            )
        )
    elif link_type in ('radiology_tool', 'imaging_protocol'):
        from models import content_links
        db.session.execute(
            content_links.delete().where(
                content_links.c.source_type == 'case',
                content_links.c.source_id == case_id,
                content_links.c.target_type == link_type,
                content_links.c.target_id == linked_id
            )
        )
    else:
        # Default: case-to-case
        db.session.execute(
            related_cases.delete().where(
                db.or_(
                    db.and_(
                        related_cases.c.case_id == case_id,
                        related_cases.c.related_case_id == linked_id
                    ),
                    db.and_(
                        related_cases.c.case_id == linked_id,
                        related_cases.c.related_case_id == case_id
                    )
                )
            )
        )

    db.session.commit()
    return jsonify({'success': True, 'message': 'Link removed'})


@app.route('/api/cases/search', methods=['GET'])
@login_required
def search_cases_for_linking():
    """Search content for the universal content linker.

    Accepts ?type= to branch search by content type.
    Default type=all searches ALL content types globally and returns
    mixed results with link_type badges for the frontend.
    """
    from models import ImagingProtocol

    query = request.args.get('q', '').strip()
    exclude_id = request.args.get('exclude', type=int)
    limit = request.args.get('limit', 20, type=int)
    search_type = request.args.get('type', 'all').strip()

    if len(query) < 2:
        return jsonify([])

    # Per-type limit when searching globally (prevent one type dominating)
    per_type_limit = min(limit, 5) if search_type == 'all' else limit

    results = []

    # ── Cases ──
    if search_type in ('all', 'case', 'related', 'similar'):
        cases_query = Case.query.filter(
            db.or_(
                Case.diagnosis.ilike(f'%{query}%'),
                Case.case_number.ilike(f'%{query}%')
            )
        )
        if exclude_id:
            cases_query = cases_query.filter(Case.id != exclude_id)
        for c in cases_query.limit(per_type_limit).all():
            results.append({
                'id': c.id,
                'case_number': c.case_number,
                'diagnosis': c.diagnosis[:100] + '...' if len(c.diagnosis or '') > 100 else c.diagnosis,
                'body_part': c.body_part.value if c.body_part else None,
                'link_type': 'case',
            })

    # ── Staging Calculators (TNMCalculatorContent) ──
    if search_type in ('all', 'algorithm'):
        from models import TNMCalculatorContent
        for calc in TNMCalculatorContent.query.filter(
            db.or_(
                TNMCalculatorContent.cancer_name.ilike(f'%{query}%'),
                TNMCalculatorContent.slug.ilike(f'%{query}%'),
                TNMCalculatorContent.body_section.ilike(f'%{query}%'),
                TNMCalculatorContent.description.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            results.append({
                'id': calc.id,
                'slug': calc.slug,
                'cancer_name': calc.cancer_name,
                'body_section': calc.body_section,
                'url': f'/tnm-calculator/{calc.slug}',
                'link_type': 'calculator',
            })

    # ── References ──
    if search_type in ('all', 'reference'):
        from models import CaseReference
        seen_ids = set()
        for ref in CaseReference.query.filter(
            db.or_(
                CaseReference.title.ilike(f'%{query}%'),
                CaseReference.journal.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            if ref.id in seen_ids:
                continue
            seen_ids.add(ref.id)
            source_case = Case.query.get(ref.case_id)
            results.append({
                'id': ref.id,
                'title': ref.title[:120] + '...' if len(ref.title or '') > 120 else ref.title,
                'ref_url': ref.url,
                'journal': ref.journal,
                'year': ref.year,
                'source_case_number': source_case.case_number if source_case else None,
                'link_type': 'reference',
            })

    # ── Reporting Algorithms (non-anatomy) ──
    if search_type in ('all', 'reporting_algorithm'):
        algo_query = ReportingAlgorithm.query.filter(
            ReportingAlgorithm.is_available == True,
            db.or_(
                ReportingAlgorithm.title.ilike(f'%{query}%'),
                ReportingAlgorithm.keywords.ilike(f'%{query}%'),
                ReportingAlgorithm.body_section.ilike(f'%{query}%'),
            )
        )
        if search_type == 'all':
            algo_query = algo_query.filter(ReportingAlgorithm.category != 'anatomy')
        for a in algo_query.limit(per_type_limit).all():
            results.append({
                'id': a.id,
                'title': a.title,
                'slug': a.slug,
                'category': a.category,
                'body_section': a.body_section,
                'origin': a.origin,
                'link_type': 'reporting_algorithm',
            })

    # ── Anatomy Snippets (ReportingAlgorithm with category='anatomy') ──
    if search_type in ('all', 'anatomy_snippet'):
        for a in ReportingAlgorithm.query.filter(
            ReportingAlgorithm.is_available == True,
            ReportingAlgorithm.category == 'anatomy',
            db.or_(
                ReportingAlgorithm.title.ilike(f'%{query}%'),
                ReportingAlgorithm.keywords.ilike(f'%{query}%'),
                ReportingAlgorithm.body_section.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            results.append({
                'id': a.id,
                'title': a.title,
                'slug': a.slug,
                'category': 'anatomy',
                'body_section': a.body_section,
                'link_type': 'anatomy_snippet',
            })

    # ── Radiology Templates ──
    if search_type in ('all', 'radiology_template'):
        for t in RadiologyTemplate.query.filter(
            RadiologyTemplate.is_available == True,
            db.or_(
                RadiologyTemplate.title.ilike(f'%{query}%'),
                RadiologyTemplate.keywords.ilike(f'%{query}%'),
                RadiologyTemplate.body_section.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            results.append({
                'id': t.id,
                'title': t.title,
                'slug': t.slug,
                'category': t.category,
                'body_section': t.body_section,
                'link_type': 'radiology_template',
            })

    # ── Pearls ──
    if search_type in ('all', 'pearl'):
        for p in RadiologyPearl.query.filter(
            db.or_(
                RadiologyPearl.pearl_text.ilike(f'%{query}%'),
                RadiologyPearl.tags.ilike(f'%{query}%'),
                RadiologyPearl.body_section.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            _plain_pearl = _re.sub(r'<[^>]+>', '', p.pearl_text or '')
            results.append({
                'id': p.id,
                'title': _plain_pearl[:120] + '...' if len(_plain_pearl) > 120 else _plain_pearl,
                'body_section': p.body_section,
                'modality': p.modality,
                'is_verified': p.is_verified,
                'link_type': 'pearl',
            })

    # ── Radiology Tools (Incidental Finding Calculators) ──
    if search_type in ('all', 'radiology_tool'):
        for ifc in IncidentalFindingCalculator.query.filter(
            IncidentalFindingCalculator.is_available == True,
            db.or_(
                IncidentalFindingCalculator.finding_name.ilike(f'%{query}%'),
                IncidentalFindingCalculator.keywords.ilike(f'%{query}%'),
                IncidentalFindingCalculator.body_section.ilike(f'%{query}%'),
                IncidentalFindingCalculator.description.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            results.append({
                'id': ifc.id,
                'title': ifc.finding_name,
                'slug': ifc.slug,
                'category': ifc.category,
                'body_section': ifc.body_section,
                'url': f'/incidental-findings/{ifc.slug}',
                'link_type': 'radiology_tool',
            })

    # ── Imaging Protocols ──
    if search_type in ('all', 'imaging_protocol'):
        for ip in ImagingProtocol.query.filter(
            ImagingProtocol.is_published == True,
            db.or_(
                ImagingProtocol.title.ilike(f'%{query}%'),
                ImagingProtocol.keywords.ilike(f'%{query}%'),
                ImagingProtocol.body_section.ilike(f'%{query}%'),
                ImagingProtocol.modality.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            results.append({
                'id': ip.id,
                'title': ip.title,
                'slug': ip.slug,
                'modality': ip.modality,
                'body_section': ip.body_section,
                'link_type': 'imaging_protocol',
            })

    # ── Learning Questions (SBA/Viva) ──
    if search_type in ('all', 'learning'):
        from models import LearningQuestion
        for lq in LearningQuestion.query.filter(
            db.or_(
                LearningQuestion.title.ilike(f'%{query}%'),
                LearningQuestion.tags.ilike(f'%{query}%'),
                LearningQuestion.description.ilike(f'%{query}%'),
                LearningQuestion.html_content.ilike(f'%{query}%'),
            )
        ).limit(per_type_limit).all():
            results.append({
                'id': lq.id,
                'title': lq.title[:120] + '...' if len(lq.title or '') > 120 else lq.title,
                'question_type': lq.question_type,
                'body_section': lq.body_section,
                'modality': lq.modality,
                'link_type': 'learning',
            })

    return jsonify(results[:limit])


# ==================== CANDIDATE NOTES API ====================

@app.route('/api/case/<int:case_id>/note', methods=['GET'])
@login_required
def get_candidate_note(case_id):
    """Get user's note for a specific case"""
    from models import CandidateNote

    # Query by generic content_type/content_key (unified with ContentInteract)
    note = CandidateNote.query.filter_by(
        content_type='case', content_key=str(case_id), user_id=current_user.id
    ).first()
    # Fallback: legacy rows that only have case_id
    if not note:
        note = CandidateNote.query.filter_by(case_id=case_id, user_id=current_user.id).first()

    if not note:
        return jsonify({'note_text': ''}), 200

    return jsonify({
        'id': note.id,
        'note_text': note.note_text,
        'created_at': note.created_at.isoformat() if note.created_at else None,
        'updated_at': note.updated_at.isoformat() if note.updated_at else None
    })


# --- ADD POST HANDLER FOR CANDIDATE NOTES ---
@app.route('/api/case/<int:case_id>/note', methods=['POST'])
@login_required
def save_candidate_note(case_id):
    """Create or update user's note for a specific case"""
    from models import CandidateNote, Case
    data = request.get_json()
    note_text = (data.get('note_text') or '').strip()
    if not note_text and note_text != '':
        return jsonify({'error': 'No note_text provided'}), 400
    # Query by generic content_type/content_key first, fallback to legacy case_id
    note = CandidateNote.query.filter_by(
        content_type='case', content_key=str(case_id), user_id=current_user.id
    ).first()
    if not note:
        note = CandidateNote.query.filter_by(case_id=case_id, user_id=current_user.id).first()
    if note:
        note.note_text = note_text
        note.updated_at = datetime.utcnow()
        # Backfill content_type/content_key on legacy rows
        if not note.content_type:
            note.content_type = 'case'
            note.content_key = str(case_id)
        action = 'updated'
    else:
        # Populate source_title + body_section from the case for My Study Notes
        _src_title = None
        _body_sec = None
        _case = Case.query.get(case_id)
        if _case:
            _src_title = _case.diagnosis[:200] if _case.diagnosis else None
            _body_sec = _case.body_part.value if _case.body_part else None
        note = CandidateNote(
            case_id=case_id, user_id=current_user.id, note_text=note_text,
            content_type='case', content_key=str(case_id),
            source_title=_src_title, body_section=_body_sec,
            created_at=datetime.utcnow(), updated_at=datetime.utcnow(),
        )
        db.session.add(note)
        action = 'created'
    try:
        db.session.commit()
        return jsonify({'success': True, 'message': f'Note {action}', 'note_text': note.note_text, 'updated_at': note.updated_at.isoformat() if note.updated_at else None})
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': str(e)}), 500


from access_control import has_case_edit_permission, has_case_view_access
from ai_prelim import AiPrelimError, generate_prelim_case_data

def verify_case_ownership(case_id):
    """
    Helper to check if the current user can access/edit the case.
    Admins and content managers: can edit all cases.
    Student contributors: can edit their own DRAFT cases.
    Other students: can only view published cases (GET only).
    Returns the case if allowed, else None.
    """
    from models import CaseStatus
    case = Case.query.get(case_id)
    if not case:
        return None
    # Admins and content managers can edit all cases
    if has_case_edit_permission(case):
        return case
    # Student contributors: can edit their own DRAFT cases (Suggest a Case)
    if (current_user.is_authenticated
            and case.created_by_user_id == current_user.id
            and case.status == CaseStatus.DRAFT):
        return case
    # Other students: only allow GET on viewable cases
    if has_case_view_access(case):
        if request.method == 'GET':
            return case
        else:
            return None
    return None

def _recover_wrapped_discussion_json(text):
    """Recover a structured-JSON discussion that was round-tripped through the
    rich-text editor.

    AI case discussions are stored as JSON (detected by the frontend renderer
    via a leading '{' + diagnosis_summary/sections keys). When an admin opens a
    case in the TinyMCE editor and saves, the editor wraps the raw JSON in
    <p>...</p> and HTML-escapes the quotes, so the stored value no longer starts
    with '{' and the renderer can no longer detect it as JSON. This unwraps that
    common case so the discussion keeps rendering as structured content.

    Returns the cleaned JSON string when recovery succeeds, otherwise the
    original text unchanged (genuine HTML/plain-text edits are left alone).
    """
    if not text or not isinstance(text, str):
        return text
    stripped = text.strip()
    # Already clean JSON — nothing to recover.
    if stripped.startswith('{'):
        return text
    # Only attempt recovery when it plausibly wraps a JSON object.
    if '{' not in stripped or '}' not in stripped:
        return text
    import re
    import html as _html
    candidate = _html.unescape(re.sub(r'<[^>]+>', '', stripped)).strip()
    if not candidate.startswith('{'):
        return text
    try:
        obj = json.loads(candidate)
    except (ValueError, TypeError):
        return text
    if isinstance(obj, dict) and ('diagnosis_summary' in obj or 'sections' in obj):
        return candidate
    return text


@app.route('/api/case/<int:case_id>', methods=['GET', 'PUT'])
@login_required
def get_case(case_id):
    """Get case details as JSON or update case"""
    # Verify ownership
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({'error': 'Unauthorized'}), 403
    
    # Handle GET request
    if request.method == 'GET':
        return jsonify({
            'id': case.id,
            'case_number': case.case_number,
            'diagnosis': case.diagnosis,
            'questions': [{'question_text': q.question_text, 'id': q.id} for q in case.question_items],
            'answers': [{'answer_text': a.answer_text, 'id': a.id} for a in case.answer_items],
            'discussion': case.discussion,
            'module': case.module.name if case.module else None,
            'body_part': case.body_part.name if case.body_part else None,
            'age_group': case.age_group.name if case.age_group else None,
            'calculator_slug': case.calculator_slug,
            'is_public': case.is_public,
            'status': case.status.name if case.status else 'DRAFT',
            'contributor_notes': case.contributor_notes or '',
            'contributor_name': case.contributor_name or '',
            'created_by_user_id': case.created_by_user_id,
        })

    # Handle PUT request (update case)
    if request.method == 'PUT':
        data = request.get_json()
        if data is None:
            return jsonify({'error': 'No data provided'}), 400
        # Update fields if present
        if 'diagnosis' in data:
            case.diagnosis = data['diagnosis']
        if 'discussion' in data:
            case.discussion = _recover_wrapped_discussion_json(data['discussion'])
        if 'module' in data:
            from models import FRCRModule
            try:
                case.module = FRCRModule[data['module']] if data['module'] else None
            except Exception:
                pass
        if 'body_part' in data:
            from models import BodyPart
            try:
                case.body_part = BodyPart[data['body_part']] if data['body_part'] else None
            except Exception:
                pass
        if 'age_group' in data:
            from models import AgeGroup
            try:
                case.age_group = AgeGroup[data['age_group']] if data['age_group'] else None
            except Exception:
                pass
        if 'calculator_slug' in data:
            case.calculator_slug = data['calculator_slug'] if data['calculator_slug'] else None
        if 'is_public' in data:
            val = data['is_public']
            if isinstance(val, bool):
                case.is_public = val
            elif isinstance(val, str):
                case.is_public = val.lower() == 'true'
            elif isinstance(val, int):
                case.is_public = val == 1
            else:
                case.is_public = False
        
        # Handle status update (with sync to is_public)
        if 'status' in data:
            from models import CaseStatus
            try:
                new_status = CaseStatus[data['status']] if data['status'] else CaseStatus.DRAFT
                case.status = new_status
                # Sync: PUBLISHED ↔ is_public (bidirectional)
                if new_status == CaseStatus.PUBLISHED:
                    case.is_public = True
                else:
                    case.is_public = False
            except (KeyError, ValueError):
                pass
        
        # Sync: If is_public is set, ensure status is PUBLISHED (bidirectional sync)
        if 'is_public' in data:
            if case.is_public and case.status != CaseStatus.PUBLISHED:
                case.status = CaseStatus.PUBLISHED
        
        # Optionally update Q&A pairs if present
        if 'pairs' in data:
            # Remove old Q&A
            from models import Question, Answer
            Question.query.filter_by(case_id=case.id).delete()
            Answer.query.filter_by(case_id=case.id).delete()
            for index, pair in enumerate(data['pairs'], start=1):
                question_text = (pair.get('question_text') or '').strip()
                answer_text = (pair.get('answer_text') or '').strip()
                if question_text:
                    q = Question(case_id=case.id, question_number=index, question_text=question_text)
                    db.session.add(q)
                if answer_text:
                    a = Answer(case_id=case.id, answer_number=index, answer_text=answer_text)
                    db.session.add(a)
        try:
            db.session.commit()
            return jsonify({'success': True, 'message': 'Case updated'})
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': str(e)}), 500


def _escape_html(text):
    if text is None:
        return ''
    return (str(text)
            .replace('&', '&amp;')
            .replace('<', '&lt;')
            .replace('>', '&gt;')
            .replace('"', '&quot;')
            .replace("'", '&#039;'))


def _format_paragraph(text):
    if not text:
        return ''
    safe = _escape_html(text).replace('\n', '<br>')
    return f'<p>{safe}</p>'


def _sanitize_ai_html(html_content):
    """
    Sanitize AI-generated HTML, allowing only safe tags and our custom CSS classes.
    Strips <script>, onclick=, etc. while preserving styled content.
    """
    import bleach

    ALLOWED_TAGS = [
        'div', 'span', 'p', 'br', 'strong', 'em', 'b', 'i', 'u',
        'h3', 'h4', 'h5', 'ul', 'ol', 'li', 'table', 'thead', 'tbody',
        'tr', 'th', 'td', 'a', 'hr', 'sup', 'sub',
        'img', 'figure', 'figcaption', 'small',
    ]
    ALLOWED_ATTRS = {
        '*': ['class', 'style'],
        'a': ['href', 'target', 'rel'],
        'td': ['colspan', 'rowspan'],
        'th': ['colspan', 'rowspan'],
        'img': ['src', 'alt', 'loading', 'width', 'height'],
    }
    return bleach.clean(
        html_content,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRS,
        strip=True,
    )


def _is_html_discussion(text):
    """Detect if discussion content is HTML (new format) vs plain text (old cached data)."""
    if not text:
        return False
    return '<div' in text or '<table' in text or 'class=' in text


def _render_json_discussion(disc: dict) -> str:
    """Render structured JSON discussion to HTML using app CSS classes.

    Supports two formats:
    1. New flexible format: {"diagnosis_summary": "...", "sections": [...]}
    2. Legacy fixed-field format: {"diagnosis_summary": "...", "key_findings": [...], ...}

    Section type → CSS class mapping:
      key_findings      → .key-finding      dangerous_anatomy → .clinical-note
      differentials     → .differential-dx  pitfalls          → .pitfall
      teaching_points   → .teaching-pearl   staging           → .staging-info
      classification    → .staging-info     imaging_approach  → .clinical-note
      complications     → .pitfall          management_impact → .key-finding
      anatomy           → .clinical-note    key_image         → .image-finding
      custom            → .teaching-pearl
    """
    parts = []

    # Diagnosis summary (shared by both formats)
    summary = disc.get('diagnosis_summary', '')
    if summary:
        parts.append(
            f'<div class="diagnosis-box">'
            f'<strong>Diagnosis Summary</strong>'
            f'<p>{_escape_html(summary)}</p>'
            f'</div>'
        )

    # --- New flexible sections format ---
    sections = disc.get('sections', [])
    if sections and isinstance(sections, list):
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            sec_type = sec.get('type', 'custom')
            title = _escape_html(sec.get('title', sec_type.replace('_', ' ').title()))
            content = sec.get('content', '')
            if not content:
                continue

            # Map section type to CSS class
            css_map = {
                'key_findings': 'key-finding', 'dangerous_anatomy': 'clinical-note',
                'differentials': 'differential-dx', 'pitfalls': 'pitfall',
                'teaching_points': 'teaching-pearl', 'staging': 'staging-info',
                'classification': 'staging-info', 'imaging_approach': 'clinical-note',
                'complications': 'pitfall', 'management_impact': 'key-finding',
                'anatomy': 'clinical-note', 'key_image': 'image-finding',
                'custom': 'teaching-pearl',
            }
            css_cls = css_map.get(sec_type, 'teaching-pearl')

            # Render content based on type and shape
            if sec_type in ('staging', 'classification') and isinstance(content, dict):
                parts.append(_render_staging_section(title, content, css_cls))
            elif sec_type == 'key_image' and isinstance(content, dict):
                mod = _escape_html(content.get('modality', ''))
                app_text = _escape_html(content.get('appearance', ''))
                search = content.get('search_term', '')
                parts.append(
                    f'<div class="{css_cls}" data-field="{sec_type}">'
                    f'<strong>{title}</strong>'
                    f'<p>On <span class="anatomy-label">{mod}</span>, look for {app_text}.'
                    f'{" [" + _escape_html(search) + "]" if search else ""}</p>'
                    f'</div>'
                )
            elif sec_type == 'key_findings' and isinstance(content, list):
                items = []
                for f in content:
                    if isinstance(f, dict):
                        name = _escape_html(f.get('finding', ''))
                        desc = _escape_html(f.get('description', ''))
                        meas = f.get('measurement')
                        meas_html = f' <span class="measurement">{_escape_html(meas)}</span>' if meas else ''
                        items.append(f'<li><span class="anatomy-label">{name}</span> &mdash; {desc}{meas_html}</li>')
                    elif isinstance(f, str):
                        items.append(f'<li>{_escape_html(f)}</li>')
                if items:
                    parts.append(
                        f'<div class="{css_cls}" data-field="{sec_type}">'
                        f'<strong>{title}</strong>'
                        f'<ul>{"".join(items)}</ul></div>'
                    )
            elif sec_type == 'differentials' and isinstance(content, list):
                items = []
                for d in content:
                    if isinstance(d, dict):
                        name = _escape_html(d.get('name', ''))
                        feat = _escape_html(d.get('distinguishing_feature', ''))
                        items.append(f'<li><strong>{name}</strong> &mdash; {feat}</li>')
                    elif isinstance(d, str):
                        items.append(f'<li>{_escape_html(d)}</li>')
                if items:
                    parts.append(
                        f'<div class="{css_cls}" data-field="{sec_type}">'
                        f'<strong>{title}</strong>'
                        f'<ul>{"".join(items)}</ul></div>'
                    )
            elif isinstance(content, list):
                # Generic list rendering (strings or objects)
                items = []
                for item in content:
                    if isinstance(item, str):
                        items.append(f'<li>{_escape_html(item)}</li>')
                    elif isinstance(item, dict):
                        # Render dict items as key-value pairs
                        line_parts = []
                        for k, v in item.items():
                            if v and v != 'null':
                                line_parts.append(f'<strong>{_escape_html(k)}:</strong> {_escape_html(str(v))}')
                        if line_parts:
                            items.append(f'<li>{" &mdash; ".join(line_parts)}</li>')
                if items:
                    parts.append(
                        f'<div class="{css_cls}" data-field="{sec_type}">'
                        f'<strong>{title}</strong>'
                        f'<ul>{"".join(items)}</ul></div>'
                    )
            elif isinstance(content, str):
                parts.append(
                    f'<div class="{css_cls}" data-field="{sec_type}">'
                    f'<strong>{title}</strong>'
                    f'<p>{_escape_html(content)}</p></div>'
                )

        return '\n'.join(parts)

    # --- Legacy fixed-field format (backward compat) ---
    for field, css_cls, default_title in [
        ('key_findings', 'key-finding', 'Key Imaging Findings'),
        ('dangerous_anatomy', 'clinical-note', 'Dangerous Anatomy'),
        ('differentials', 'differential-dx', 'Key Differentials'),
        ('pitfalls', 'pitfall', 'Pitfalls & Must-Not-Miss'),
        ('teaching_points', 'teaching-pearl', 'Teaching Points'),
    ]:
        data = disc.get(field, [])
        if not data or not isinstance(data, list):
            continue
        items = []
        for item in data:
            if isinstance(item, str):
                items.append(f'<li>{_escape_html(item)}</li>')
            elif isinstance(item, dict):
                vals = [f'{_escape_html(str(v))}' for v in item.values() if v and str(v) != 'null']
                if vals:
                    items.append(f'<li>{" &mdash; ".join(vals)}</li>')
        if items:
            parts.append(
                f'<div class="{css_cls}" data-field="{field}">'
                f'<strong>{default_title}</strong>'
                f'<ul>{"".join(items)}</ul></div>'
            )

    staging = disc.get('staging')
    if staging and isinstance(staging, dict):
        parts.append(_render_staging_section('Staging', staging, 'staging-info'))

    key_image = disc.get('key_image')
    if key_image and isinstance(key_image, dict):
        mod = _escape_html(key_image.get('modality', ''))
        app_text = _escape_html(key_image.get('appearance', ''))
        search = key_image.get('search_term', '')
        parts.append(
            f'<div class="image-finding" data-field="key_image">'
            f'<strong>Key Image</strong>'
            f'<p>On <span class="anatomy-label">{mod}</span>, look for {app_text}.'
            f'{" [" + _escape_html(search) + "]" if search else ""}</p>'
            f'</div>'
        )

    return '\n'.join(parts)


def _render_staging_section(title: str, staging: dict, css_cls: str) -> str:
    """Render a staging/classification/grading section as a table.

    Flexibly detects column structure from the data — the AI may use
    stage/grade/category as the label key, and description/probability/
    recommendation/management as value keys.
    """
    system = _escape_html(staging.get('system', ''))
    stages = staging.get('stages') or staging.get('grades') or staging.get('categories', [])
    heading = f'{title}: {system}' if system else title
    if not stages:
        desc = staging.get('description', '')
        if desc:
            return (
                f'<div class="{css_cls}" data-field="staging">'
                f'<strong>{_escape_html(heading)}</strong>'
                f'<p>{_escape_html(desc)}</p></div>'
            )
        return ''

    # Auto-detect columns from first row
    _label_keys = ['stage', 'grade', 'category', 'name', 'class', 'type', 'level']
    _skip_keys = set()  # keys used as label
    sample = stages[0] if stages and isinstance(stages[0], dict) else {}
    label_key = None
    for lk in _label_keys:
        if lk in sample:
            label_key = lk
            _skip_keys.add(lk)
            break
    # Collect all other keys as value columns (ordered by first appearance)
    value_keys = []
    for s in stages:
        if isinstance(s, dict):
            for k in s:
                if k not in _skip_keys and k not in value_keys:
                    value_keys.append(k)

    # Build header
    label_header = _escape_html((label_key or 'Item').replace('_', ' ').title())
    header = f'<th>{label_header}</th>'
    for vk in value_keys:
        header += f'<th>{_escape_html(vk.replace("_", " ").title())}</th>'

    # Build rows
    rows = ''
    for s in stages:
        if isinstance(s, dict):
            label = _escape_html(s.get(label_key, '') if label_key else '')
            rows += f'<tr><td><strong>{label}</strong></td>'
            for vk in value_keys:
                val = s.get(vk, '')
                rows += f'<td>{_escape_html(str(val))}</td>'
            rows += '</tr>'
    if not rows:
        return ''
    result = (
        f'<div class="{css_cls}" data-field="staging">'
        f'<strong>{_escape_html(heading)}</strong>'
        f'<table class="table table-sm table-bordered"><thead><tr>{header}</tr></thead>'
        f'<tbody>{rows}</tbody></table></div>'
    )
    key_stages = staging.get('key_stages', '')
    if key_stages:
        result += f'<p class="subtle-text">{_escape_html(key_stages)}</p>'
    return result


def _build_ai_discussion_html(output, provider, model_name):
    """
    Build HTML for AI-generated discussion content.

    Uses wrapper div with data-ai-generated="true" attribute for simple detection and removal.
    The wrapper provides visual distinction (orange background) and is removed when
    the case is saved and published, making the content appear as normal text.

    Handles both new HTML-formatted discussions (sanitized with bleach) and
    old plain-text discussions (escaped + newline conversion) for backward compat.
    """
    sections = []
    timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')

    # Wrap entire AI-generated content in a single wrapper div with data attribute
    sections.append('<div data-ai-generated="true" class="ai-generated-wrapper">')

    # Discussion section
    discussion = (output or {}).get('discussion', '')
    if discussion:
        sections.append('<h4>Discussion</h4>')
        if isinstance(discussion, dict):
            # New JSON format: render structured discussion to HTML
            sections.append(_render_json_discussion(discussion))
        elif _is_html_discussion(discussion):
            # Legacy HTML format: sanitize HTML, preserving our CSS classes
            sections.append(_sanitize_ai_html(discussion))
        else:
            # Old cached plain text: escape and convert newlines
            safe_discussion = _escape_html(discussion).replace('\n\n', '</p><p>').replace('\n', '<br>')
            sections.append(f'<p>{safe_discussion}</p>')

    # Safety checklist — styled as .pitfall callout box
    checklist = (output or {}).get('safety_checklist', []) or []
    if checklist:
        items = ''.join(f'<li>{_escape_html(item)}</li>' for item in checklist if item)
        if items:
            sections.append(
                '<div class="pitfall">'
                '<strong>Safety Checklist</strong>'
                f'<ul>{items}</ul>'
                '</div>'
            )

    # Sources/References — styled as .indent-block
    sources = (output or {}).get('sources', []) or []
    if sources:
        source_items = []
        for item in sources:
            title = _escape_html(item.get('title', 'Source'))
            url = item.get('url', '').strip()
            journal = _escape_html(item.get('journal', ''))
            raw_journal = (item.get('journal') or '').strip().lower()

            # Auto-resolve URL if not provided or if AI hallucinated one
            if not url or 'radiopaedia' in url:
                if 'radiopaedia' in raw_journal or 'radiopaedia' in url:
                    # Build Radiopaedia search URL from title (more reliable than AI-generated URLs)
                    search_q = _quote_plus(item.get('title', ''))
                    url = f'https://radiopaedia.org/search?q={search_q}&scope=articles'
                elif item.get('title'):
                    # Google Scholar search for journal articles
                    search_q = _quote_plus(item.get('title', ''))
                    url = f'https://scholar.google.com/scholar?q={search_q}'

            if url:
                safe_url = _escape_html(url)
                link_text = title
                if journal:
                    link_text += f' — <em>{journal}</em>'
                source_items.append(
                    f'<li>'
                    f'<a href="{safe_url}" target="_blank" rel="noopener noreferrer">{link_text}</a>'
                    f'</li>'
                )
            else:
                source_items.append(f'<li>{title}{" — <em>" + journal + "</em>" if journal else ""}</li>')
        if source_items:
            sections.append(
                '<div class="indent-block">'
                '<strong>Sources &amp; References</strong>'
                f"<ul>{''.join(source_items)}</ul>"
                '</div>'
            )

    # Warnings — styled as .clinical-note callout
    warnings = (output or {}).get('warnings', []) or []
    if warnings:
        warning_text = '; '.join(_escape_html(w) for w in warnings if w)
        if warning_text:
            sections.append(
                f'<div class="clinical-note"><strong>Warnings:</strong> {warning_text}</div>'
            )

    # Appended images (from Radiopaedia fetch, stored separately for JSON discussions)
    appended_images = (output or {}).get('_appended_images_html', '')
    if appended_images:
        sections.append(appended_images)

    # Close the wrapper div
    sections.append('</div>')

    return ''.join(sections)


# ==================== AI DIAGNOSIS CACHE HELPERS ====================

def check_ai_diagnosis_cache(diagnosis, provider, model_name):
    """
    Check if this diagnosis + model combination has been cached.
    Returns cache entry if exists, None otherwise.
    """
    from models import AiDiagnosisCache
    normalized_diagnosis = diagnosis.strip().lower()
    cache_entry = AiDiagnosisCache.query.filter_by(
        diagnosis=normalized_diagnosis,
        provider=provider,
        model_name=model_name
    ).first()
    return cache_entry


def get_all_models_for_diagnosis(diagnosis):
    """
    Get all models that have been used for this diagnosis.
    Returns list of dicts with provider and model_name.
    """
    from models import AiDiagnosisCache
    normalized_diagnosis = diagnosis.strip().lower()
    cache_entries = AiDiagnosisCache.query.filter_by(
        diagnosis=normalized_diagnosis
    ).all()
    return [
        {'provider': entry.provider, 'model_name': entry.model_name}
        for entry in cache_entries
    ]


def update_ai_diagnosis_cache(diagnosis, provider, model_name, case_id, user_id):
    """
    Update or create cache entry for this diagnosis + model combination.
    """
    from models import AiDiagnosisCache
    normalized_diagnosis = diagnosis.strip().lower()
    
    cache_entry = AiDiagnosisCache.query.filter_by(
        diagnosis=normalized_diagnosis,
        provider=provider,
        model_name=model_name
    ).first()
    
    if cache_entry:
        # Update existing entry
        cache_entry.query_count += 1
        cache_entry.last_queried_at = datetime.utcnow()
    else:
        # Create new entry
        cache_entry = AiDiagnosisCache(
            diagnosis=normalized_diagnosis,
            provider=provider,
            model_name=model_name,
            first_case_id=case_id,
            first_user_id=user_id,
            query_count=1,
            first_generated_at=datetime.utcnow(),
            last_queried_at=datetime.utcnow()
        )
        db.session.add(cache_entry)
    
    db.session.commit()
    return cache_entry


@app.route('/api/case/<int:case_id>/ai-prelim/check-cache', methods=['GET'])
@login_required
def check_ai_prelim_cache(case_id):
    """
    Check if AI generation for this diagnosis has been cached.
    Returns cache status and available models.
    """
    try:
        case = verify_case_ownership(case_id)
        if not case:
            return jsonify({'error': 'Unauthorized'}), 403
        
        if not case.diagnosis or not case.diagnosis.strip():
            return jsonify({
                'cached': False,
                'has_stored_data': False,
                'message': 'No diagnosis available'
            })

        # Support both model (new) and provider (legacy) parameters
        model_name = request.args.get('model', '').strip()

        # If model not specified, get default from environment (same as ai_prelim.py)
        if not model_name:
            import os
            model_name = os.getenv("CLAUDE_MODEL", "claude-sonnet-4-6")

        # Check for stored AI data (AiPrelimCaseData) for reload capability
        has_stored_data = False
        stored_data_info = None
        try:
            from models import AiPrelimCaseData
            stored = AiPrelimCaseData.query.filter_by(case_id=case_id).order_by(AiPrelimCaseData.created_at.desc()).first()
            if stored:
                has_stored_data = True
                stored_data_info = {
                    'provider': stored.provider,
                    'model_name': stored.model_name,
                    'generated_at': stored.created_at.isoformat() if stored.created_at else None,
                }
        except Exception:
            pass  # Table may not exist yet

        # Try to check cache, but handle case where table doesn't exist yet
        try:
            cache_entry = check_ai_diagnosis_cache(case.diagnosis, 'claude', model_name)
            all_models = get_all_models_for_diagnosis(case.diagnosis)
        except Exception as e:
            # Table might not exist yet (migration not run)
            # Return not cached so user can proceed
            return jsonify({
                'cached': False,
                'has_stored_data': has_stored_data,
                'stored_data_info': stored_data_info,
                'message': 'Cache check unavailable (migration may be pending)',
                'all_used_models': [],
                'requested_model': model_name,
            })

        return jsonify({
            'cached': cache_entry is not None,
            'has_stored_data': has_stored_data,
            'stored_data_info': stored_data_info,
            'cache_entry': {
                'provider': cache_entry.provider if cache_entry else None,
                'model_name': cache_entry.model_name if cache_entry else None,
                'first_generated_at': cache_entry.first_generated_at.isoformat() if cache_entry else None,
                'query_count': cache_entry.query_count if cache_entry else 0,
            } if cache_entry else None,
            'all_used_models': all_models,
            'requested_model': model_name,
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        # Return not cached so user can proceed
        return jsonify({
            'cached': False,
            'has_stored_data': False,
            'error': str(e),
            'message': 'Cache check failed, proceeding anyway',
            'all_used_models': [],
        }), 200  # Return 200 so frontend doesn't treat it as error


def _apply_qa_pairs_from_output(case, output):
    """Create Question/Answer records from AI output qa_pairs. Returns list of added pairs."""
    existing_questions = Question.query.filter_by(case_id=case.id).count()
    existing_answers = Answer.query.filter_by(case_id=case.id).count()
    next_q_number = existing_questions + 1
    next_a_number = existing_answers + 1

    added_pairs = []
    for pair in output.get('qa_pairs', []) or []:
        question_text = (pair.get('question') or '').strip()
        answer_text = (pair.get('answer') or '').strip()
        if not question_text and not answer_text:
            continue

        # Wrap AI-generated Q&A in wrapper divs with data attribute
        if question_text:
            question_text = f'<div data-ai-generated="true" class="ai-generated-wrapper">{question_text}</div>'
        if answer_text:
            answer_text = f'<div data-ai-generated="true" class="ai-generated-wrapper">{answer_text}</div>'

        if question_text:
            q = Question(case_id=case.id, question_number=next_q_number, question_text=question_text)
            db.session.add(q)
            next_q_number += 1
        if answer_text:
            a = Answer(case_id=case.id, answer_number=next_a_number, answer_text=answer_text)
            db.session.add(a)
            next_a_number += 1
        added_pairs.append({'question': question_text, 'answer': answer_text})
    return added_pairs


def _apply_discussion_from_output(case, output, provider, model_name):
    """Store AI discussion in case.discussion. JSON discussions stored as JSON string.
    Returns discussion_html string for the API response (frontend preview)."""
    discussion = (output or {}).get('discussion', '')

    if isinstance(discussion, dict):
        # NEW: Store structured JSON as a JSON string — frontend renders to HTML at view time
        # Add metadata for rendering context
        discussion['_meta'] = {
            'provider': provider,
            'model': model_name,
            'generated_at': datetime.utcnow().isoformat(),
        }
        if case.created_by_user_id:
            creator = User.query.get(case.created_by_user_id)
            if creator and creator.full_name:
                discussion['_meta']['contributor'] = creator.full_name
        # Append images HTML if present
        appended_images = (output or {}).get('_appended_images_html', '')
        if appended_images:
            discussion['_appended_images_html'] = appended_images
        case.discussion = json.dumps(discussion)
        # Return rendered HTML for API response (immediate preview)
        return _build_ai_discussion_html(output, provider, model_name)

    # Legacy: HTML or plain text discussion — store as before with wrapper + footer
    discussion_html = _build_ai_discussion_html(output, provider, model_name)
    if discussion_html:
        existing_discussion = case.discussion or ''
        separator = '\n' if existing_discussion else ''

        timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')
        contributor_line = ''
        if case.created_by_user_id:
            creator = User.query.get(case.created_by_user_id)
            if creator and creator.full_name:
                contributor_line = f'with inputs from <strong>{_escape_html(creator.full_name)}</strong> '
        attribution = (
            f'<p style="font-size: 0.82em; color: #8b94a3; font-style: italic; margin: 4px 0 0 0;">'
            f'Generated {contributor_line}by RadInsights Intelligence on {_escape_html(timestamp)}</p>'
        )

        footer = f'''<!-- Footer -->
<div style="background: #f3f4f6; padding: 12px 16px; border-top: 1px solid #e5e7eb; margin-top: 20px; border-radius: 0 0 8px 8px;">
    {attribution}
    <div style="display: flex; align-items: center; justify-content: flex-end; gap: 8px; margin-top: 6px;">
        <img style="width: 30px; height: 30px; object-fit: contain;" src="https://res.cloudinary.com/dx7b7chvn/image/upload/f_auto,q_auto,w_300/v1769503548/frcr-rev-logo-transp_o2hmrq.png" alt="RadiologyInsights Logo">
        <span style="font-size: 0.85em; color: #6b7280;">&copy; All rights reserved RadiologyInsights</span>
    </div>
</div>'''
        case.discussion = f"{existing_discussion}{separator}{discussion_html}{footer}"
    return discussion_html


@app.route('/api/case/<int:case_id>/ai-prelim', methods=['POST'])
@login_required
def generate_preliminary_case_data(case_id):
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({'error': 'Unauthorized'}), 403

    from access_control import has_case_edit_permission
    if not has_case_edit_permission(case):
        return jsonify({'error': 'Access denied'}), 403

    # Support both JSON and FormData (when PDFs are uploaded)
    if request.content_type and 'multipart/form-data' in request.content_type:
        data = request.form
    else:
        data = request.get_json() or {}

    # Support both model (new) and provider (legacy) parameters
    model = data.get('model', 'claude-sonnet-4-6')
    notes = (data.get('notes') or '').strip()
    force_regenerate = data.get('force_regenerate', False)
    if isinstance(force_regenerate, str):
        force_regenerate = force_regenerate.lower() not in ('false', '0', '')

    if not case.diagnosis or not case.diagnosis.strip():
        return jsonify({'error': 'Diagnosis is required'}), 400

    # Check cache (unless user explicitly chose to regenerate)
    if not force_regenerate:
        cache_entry = check_ai_diagnosis_cache(case.diagnosis, 'claude', model)
        if cache_entry:
            # Return cache warning - frontend will show dialog
            all_models = get_all_models_for_diagnosis(case.diagnosis)
            return jsonify({
                'error': 'CACHED',
                'message': f'This diagnosis has already been generated using {cache_entry.model_name}.',
                'cache_info': {
                    'provider': cache_entry.provider,
                    'model_name': cache_entry.model_name,
                    'first_generated_at': cache_entry.first_generated_at.isoformat(),
                    'query_count': cache_entry.query_count,
                },
                'all_used_models': all_models,
                'requested_model': model,
            }), 200  # 200 because this is expected behavior, not an error

    sources = [
        'https://radiologyassistant.nl',
        'https://radiopaedia.org',
        'https://www.nice.org.uk',
        'https://www.canstaging.org',
        'https://www.mdcalc.com',
    ]

    # Build additional context + extract reference images from optional user inputs
    instructions = (data.get('instructions') or '').strip()
    if request.content_type and 'multipart/form-data' in request.content_type:
        reference_urls = request.form.getlist('reference_url')
        pdf_files = request.files.getlist('pdf')
    else:
        reference_urls = data.get('reference_urls') or ([data['reference_url']] if data.get('reference_url') else [])
        pdf_files = []
    from reporting_routes import _build_generation_context
    additional_context, ref_images = _build_generation_context(instructions, reference_urls, pdf_files)

    context = {
        'diagnosis': case.diagnosis,
        'module': case.module.name if case.module else '',
        'body_part': case.body_part.name if case.body_part else '',
        'notes': notes,
        'existing_summary': case.discussion or '',
        'sources': sources,
        'additional_context': additional_context,
    }

    try:
        result = generate_prelim_case_data(context, provider='claude', model=model)
    except AiPrelimError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'error': f'RadInsights Intelligence generation failed: {exc}'}), 500

    # Track AI usage
    try:
        from ai_cost_tracker import track_ai_call
        _usage = result.get('usage', {})
        track_ai_call(current_user.id, 'generate_case_data',
                      model=result.get('model', ''),
                      input_tokens=_usage.get('input_tokens', 0),
                      output_tokens=_usage.get('output_tokens', 0),
                      input_summary=f"case: {case.diagnosis[:200]}")
    except Exception:
        pass

    output = result.get('output', {})

    # Fetch Radiopaedia images + combine with reference images from URL/PDF
    try:
        from ai_pearl_generator import fetch_radiopaedia_images, render_reference_images_html
        modality_str = case.module.name if case.module else ''
        rp_images = fetch_radiopaedia_images(case.diagnosis, modality=modality_str, max_images=3)
        all_images = rp_images + ref_images
        all_images = all_images[:5]
        if all_images:
            captions = output.get('image_captions', [])
            image_html = render_reference_images_html(all_images, captions)
            disc = output.get('discussion', '')
            if isinstance(disc, dict):
                # JSON discussion: store images separately, renderer will append
                output['_appended_images_html'] = image_html
            else:
                output['discussion'] = disc + image_html
    except Exception as img_exc:
        logger.warning("Failed to add images to case discussion: %s", img_exc)

    added_pairs = _apply_qa_pairs_from_output(case, output)
    discussion_html = _apply_discussion_from_output(case, output, result.get('provider', 'claude'), result.get('model', ''))

    # Run Cross-Model Verification (Gemini peer review) on the discussion
    peer_review_data = {}
    try:
        from radinsight_peer_review import peer_review
        pr_input = discussion_html or output.get('discussion', '')
        if pr_input:
            peer_review_data = peer_review(
                ai_output=pr_input,
                topic=case.diagnosis or '',
                context='teaching',
                content_type='case',
                content_id=str(case.id),
                body_section=case.body_part.value if case.body_part else '',
                modality=case.module.name if case.module else '',
                is_admin=getattr(current_user, 'is_admin', False),
            )
    except Exception as pr_exc:
        logger.warning("Peer review failed for case %s: %s", case.id, pr_exc)

    from models import AiPrelimCaseData
    audit = AiPrelimCaseData(
        case_id=case.id,
        created_by_user_id=current_user.id,
        provider=result.get('provider', 'claude'),
        model_name=result.get('model', ''),
        prompt_version=result.get('prompt_version', 'v1'),
        request_payload=json.dumps(context),
        response_payload=json.dumps(result),
    )
    db.session.add(audit)

    # Update diagnosis cache
    try:
        update_ai_diagnosis_cache(
            diagnosis=case.diagnosis,
            provider=result.get('provider', 'claude'),
            model_name=result.get('model', model),
            case_id=case.id,
            user_id=current_user.id
        )
    except Exception as cache_exc:
        pass  # Log but don't fail the request if cache update fails

    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return jsonify({'error': f'Failed to save AI data: {exc}'}), 500

    _usage = result.get('usage', {})
    _model = result.get('model', '')
    _model_label = MODEL_COSTS.get(_model, {}).get('name', _model) if 'MODEL_COSTS' in dir() else _model
    return jsonify({
        'success': True,
        'added_pairs': added_pairs,
        'pairs_count': len(added_pairs),
        'discussion_html': discussion_html,
        'discussion_appended': bool(discussion_html),
        'warnings': output.get('warnings', []),
        'provider': result.get('provider', 'claude'),
        'model': _model,
        'usage': {
            'input_tokens': _usage.get('input_tokens', 0),
            'output_tokens': _usage.get('output_tokens', 0),
        },
    })


# =========================================================================
# OSCE CASE GENERATION API
# =========================================================================

@app.route('/api/osce/generate', methods=['POST'])
@login_required
def generate_osce_case_api():
    """Generate an OSCE case via ai_osce.py. Admin only."""
    if not getattr(current_user, 'is_admin', False):
        return jsonify({'error': 'Admin access required'}), 403

    data = request.get_json() or {}
    diagnosis = (data.get('diagnosis') or '').strip()
    modality = (data.get('modality') or '').strip()
    category = (data.get('category') or '').strip()
    tags = (data.get('tags') or '').strip()
    notes = (data.get('notes') or '').strip()

    if not modality:
        return jsonify({'error': 'Modality is required'}), 400
    if not category:
        return jsonify({'error': 'Category is required'}), 400
    if category.lower() != 'normal' and not diagnosis:
        return jsonify({'error': 'Diagnosis is required for pathological cases'}), 400

    from ai_osce import AiOsceError, generate_osce_case, render_osce_html

    context = {
        'diagnosis': diagnosis,
        'modality': modality,
        'category': category,
        'tags': tags,
        'notes': notes,
    }

    try:
        result = generate_osce_case(context)
    except AiOsceError as exc:
        return jsonify({'error': str(exc)}), 400
    except Exception as exc:
        return jsonify({'error': f'OSCE generation failed: {exc}'}), 500

    # Track AI usage
    try:
        from ai_cost_tracker import track_ai_call
        _usage = result.get('usage', {})
        track_ai_call(current_user.id, 'generate_osce_case',
                      model=result.get('model', ''),
                      input_tokens=_usage.get('input_tokens', 0),
                      output_tokens=_usage.get('output_tokens', 0),
                      input_summary=f"osce: {diagnosis or 'Normal ' + modality}")
    except Exception:
        pass

    output = result.get('output', {})
    html = render_osce_html(output)

    _usage = result.get('usage', {})
    return jsonify({
        'success': True,
        'output': output,
        'html': html,
        'model': result.get('model', ''),
        'usage': {
            'input_tokens': _usage.get('input_tokens', 0),
            'output_tokens': _usage.get('output_tokens', 0),
        },
    })


@app.route('/api/case/<int:case_id>/ai-prelim/reload', methods=['POST'])
@login_required
def reload_preliminary_case_data(case_id):
    """Reload Q&A and discussion from stored AI response_payload without calling the AI again."""
    case = verify_case_ownership(case_id)
    if not case:
        return jsonify({'error': 'Unauthorized'}), 403

    from access_control import has_case_edit_permission
    if not has_case_edit_permission(case):
        return jsonify({'error': 'Access denied'}), 403

    from models import AiPrelimCaseData
    stored = AiPrelimCaseData.query.filter_by(case_id=case_id).order_by(AiPrelimCaseData.created_at.desc()).first()
    if not stored:
        return jsonify({'error': 'No stored AI data found for this case'}), 404

    try:
        result = json.loads(stored.response_payload)
    except (json.JSONDecodeError, TypeError):
        return jsonify({'error': 'Stored AI data is corrupt'}), 500

    output = result.get('output', {})

    # Delete existing Q&A for this case
    Question.query.filter_by(case_id=case.id).delete()
    Answer.query.filter_by(case_id=case.id).delete()
    # Clear discussion
    case.discussion = ''

    added_pairs = _apply_qa_pairs_from_output(case, output)
    discussion_html = _apply_discussion_from_output(case, output, stored.provider, stored.model_name)

    try:
        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return jsonify({'error': f'Failed to reload AI data: {exc}'}), 500

    return jsonify({
        'success': True,
        'reloaded': True,
        'originally_generated_at': stored.created_at.isoformat() if stored.created_at else None,
        'added_pairs': added_pairs,
        'pairs_count': len(added_pairs),
        'discussion_html': discussion_html,
        'discussion_appended': bool(discussion_html),
        'provider': stored.provider,
        'model': stored.model_name,
    })


@app.route('/api/case/<int:case_id>/note', methods=['DELETE'])
@login_required
def delete_candidate_note(case_id):
    """Delete user's note for a case"""
    from models import CandidateNote

    note = CandidateNote.query.filter_by(
        content_type='case', content_key=str(case_id), user_id=current_user.id
    ).first()
    if not note:
        note = CandidateNote.query.filter_by(case_id=case_id, user_id=current_user.id).first()
    
    if note:
        db.session.delete(note)
        db.session.commit()
        return jsonify({'success': True, 'message': 'Note deleted'})
    
    return jsonify({'error': 'Note not found'}), 404


# ==================== CASE REFERENCES API (PUBLIC) ====================

@app.route('/api/case/<int:case_id>/references', methods=['GET'])
@login_required
def get_case_references_public(case_id):
    """Get all references for a case (for viewing)"""
    from models import Case, CaseReference
    
    case = Case.query.get_or_404(case_id)
    references = CaseReference.query.filter_by(case_id=case_id).order_by(CaseReference.ref_number).all()
    
    return jsonify({
        'success': True,
        'case_id': case_id,
        'references': [ref.to_dict() for ref in references]
    })


# ==================== TNM REFERENCES API (PUBLIC) ====================

@app.route('/api/tnm/<int:disease_site_id>/references', methods=['GET'])
@login_required
def get_tnm_references_public(disease_site_id):
    """Get all references for a TNM disease site (for viewing by students and admins)"""
    from models import AJCCDiseaseSite, TnmReference
    
    disease = AJCCDiseaseSite.query.get_or_404(disease_site_id)
    references = TnmReference.query.filter_by(disease_site_id=disease_site_id).order_by(TnmReference.ref_number).all()
    
    return jsonify({
        'success': True,
        'disease_site_id': disease_site_id,
        'references': [ref.to_dict() for ref in references]
    })


# ==================== TEXT HIGHLIGHTS API ====================

@app.route('/api/case/<int:case_id>/highlights', methods=['GET'])
@login_required
def get_highlights(case_id):
    """Get all highlights for a case by current user"""
    from models import TextHighlight

    # Query by generic content_type/content_key, with legacy fallback
    highlights = TextHighlight.query.filter_by(
        content_type='case', content_key=str(case_id), user_id=current_user.id
    ).all()
    if not highlights:
        highlights = TextHighlight.query.filter_by(case_id=case_id, user_id=current_user.id).all()
    
    return jsonify({
        'success': True,
        'highlights': [{
            'id': h.id,
            'text_content': h.text_content,
            'highlight_color': h.highlight_color,
            'field_name': h.field_name,
            'context_before': h.context_before,
            'context_after': h.context_after,
            'created_at': h.created_at.isoformat() if h.created_at else None
        } for h in highlights]
    })


@app.route('/api/case/<int:case_id>/highlight', methods=['POST'])
@login_required
def add_highlight(case_id):
    """Add a new text highlight"""
    from models import TextHighlight
    
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid or missing JSON data'}), 400
    
    text_content = data.get('text_content', '').strip()
    highlight_color = data.get('highlight_color', 'yellow')
    field_name = data.get('field_name', 'discussion')
    context_before = data.get('context_before', '')[:100] if data.get('context_before') else None
    context_after = data.get('context_after', '')[:100] if data.get('context_after') else None
    
    if not text_content:
        return jsonify({'error': 'Text content required'}), 400
    
    # Validate color
    valid_colors = ['yellow', 'green', 'pink', 'blue']
    if highlight_color not in valid_colors:
        return jsonify({'error': 'Invalid color'}), 400
    
    highlight = TextHighlight(
        case_id=case_id,
        user_id=current_user.id,
        text_content=text_content,
        highlight_color=highlight_color,
        field_name=field_name,
        context_before=context_before,
        context_after=context_after,
        content_type='case',
        content_key=str(case_id),
    )
    
    db.session.add(highlight)
    db.session.commit()
    
    return jsonify({
        'success': True,
        'highlight': {
            'id': highlight.id,
            'text_content': highlight.text_content,
            'highlight_color': highlight.highlight_color,
            'field_name': highlight.field_name,
            'context_before': highlight.context_before,
            'context_after': highlight.context_after
        }
    })


@app.route('/api/highlight/<int:highlight_id>', methods=['DELETE'])
@login_required
def delete_highlight(highlight_id):
    """Delete a highlight"""
    from models import TextHighlight
    
    highlight = TextHighlight.query.get(highlight_id)
    
    if not highlight:
        return jsonify({'error': 'Highlight not found'}), 404
    
    # Verify ownership
    if highlight.user_id != current_user.id:
        return jsonify({'error': 'Unauthorized'}), 403
    
    db.session.delete(highlight)
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Highlight deleted'})


# ==================== FORUM API ====================

@app.route('/api/case/<int:case_id>/forum/messages', methods=['GET'])
@login_required
def get_forum_messages(case_id):
    """Get all forum messages for a case, sorted by votes (pinned first)"""
    from models import ForumMessage, ForumMessageVote
    
    # Get all non-deleted messages for this case (generic content_type/content_key with legacy fallback)
    messages = ForumMessage.query.filter_by(
        content_type='case', content_key=str(case_id), is_deleted=False
    ).all()
    if not messages:
        messages = ForumMessage.query.filter_by(case_id=case_id, is_deleted=False).all()
    
    # Get current user's votes for these messages
    user_votes = {}
    if current_user.is_authenticated:
        votes = ForumMessageVote.query.filter(
            ForumMessageVote.message_id.in_([m.id for m in messages]),
            ForumMessageVote.user_id == current_user.id
        ).all()
        user_votes = {v.message_id: v.vote_value for v in votes}
    
    # Format response
    result = []
    for msg in messages:
        result.append({
            'id': msg.id,
            'content': msg.content,
            'vote_score': msg.vote_score,
            'is_pinned': msg.is_pinned,
            'user_vote': user_votes.get(msg.id, 0),
            'author_name': msg.author.get_display_name() if msg.author else 'User',
            'author_id': msg.user_id,
            'author_avatar': msg.author.profile_picture if msg.author and msg.author.profile_picture else None,
            'is_own': msg.user_id == current_user.id,
            'image_url': msg.image_url,
            'image_thumbnail_url': msg.image_thumbnail_url,
            'flag_count': msg.flag_count or 0,
            'created_at': msg.created_at.isoformat() if msg.created_at else None
        })
    
    # Sort: pinned first, then by vote_score desc, then by created_at desc (newest first as tiebreaker)
    # Using Python's stable sort: first sort by tiebreaker, then by primary keys
    result.sort(key=lambda x: x['created_at'] or '', reverse=True)  # Newest first (tiebreaker)
    result.sort(key=lambda x: (-int(x['is_pinned']), -x['vote_score']))  # Primary sort (stable)
    
    return jsonify({'success': True, 'messages': result})


@app.route('/api/case/<int:case_id>/forum/message', methods=['POST'])
@login_required
def post_forum_message(case_id):
    """Post a new forum message (with optional image)"""
    from models import ForumMessage
    
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid or missing JSON data'}), 400
    
    content = data.get('content', '').strip()
    if not content:
        return jsonify({'error': 'Message content required'}), 400
    
    # Limit message length
    if len(content) > 5000:
        return jsonify({'error': 'Message too long (max 5000 characters)'}), 400
    
    # Optional image fields (from Cloudinary upload)
    image_url = data.get('image_url')
    image_public_id = data.get('image_public_id')
    image_thumbnail_url = data.get('image_thumbnail_url')
    
    message = ForumMessage(
        case_id=case_id,
        user_id=current_user.id,
        content=content,
        vote_score=0,
        is_pinned=False,
        image_url=image_url,
        image_public_id=image_public_id,
        image_thumbnail_url=image_thumbnail_url,
        content_type='case',
        content_key=str(case_id),
    )
    
    db.session.add(message)
    db.session.commit()
    
    return jsonify({
        'success': True,
        'message': {
            'id': message.id,
            'content': message.content,
            'vote_score': message.vote_score,
            'is_pinned': message.is_pinned,
            'user_vote': 0,
            'author_name': current_user.get_display_name(),
            'author_id': current_user.id,
            'author_avatar': current_user.profile_picture if current_user.profile_picture else None,
            'is_own': True,
            'image_url': message.image_url,
            'image_thumbnail_url': message.image_thumbnail_url,
            'created_at': message.created_at.isoformat()
        }
    })


@app.route('/api/forum/message/<int:message_id>/vote', methods=['POST'])
@login_required
def vote_forum_message(message_id):
    """Vote on a forum message (+1 upvote, -1 downvote, 0 remove vote)"""
    from models import ForumMessage, ForumMessageVote
    
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid or missing JSON data'}), 400
    
    vote_value = data.get('vote', 0)
    if vote_value not in [-1, 0, 1]:
        return jsonify({'error': 'Invalid vote value'}), 400
    
    message = ForumMessage.query.get(message_id)
    if not message or message.is_deleted:
        return jsonify({'error': 'Message not found'}), 404
    
    # Check for existing vote
    existing_vote = ForumMessageVote.query.filter_by(
        message_id=message_id,
        user_id=current_user.id
    ).first()
    
    old_vote_value = existing_vote.vote_value if existing_vote else 0
    
    if vote_value == 0:
        # Remove vote
        if existing_vote:
            message.vote_score -= existing_vote.vote_value
            db.session.delete(existing_vote)
    elif existing_vote:
        # Update existing vote
        message.vote_score -= existing_vote.vote_value
        message.vote_score += vote_value
        existing_vote.vote_value = vote_value
    else:
        # New vote
        new_vote = ForumMessageVote(
            message_id=message_id,
            user_id=current_user.id,
            vote_value=vote_value
        )
        db.session.add(new_vote)
        message.vote_score += vote_value
    
    db.session.commit()
    
    return jsonify({
        'success': True,
        'new_score': message.vote_score,
        'user_vote': vote_value
    })


@app.route('/api/forum/message/<int:message_id>/pin', methods=['POST'])
@login_required
def toggle_pin_forum_message(message_id):
    """Toggle pin status of a forum message (admin only)"""
    from models import ForumMessage, UserRole
    
    # Check admin permission
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    message = ForumMessage.query.get(message_id)
    if not message or message.is_deleted:
        return jsonify({'error': 'Message not found'}), 404
    
    message.is_pinned = not message.is_pinned
    db.session.commit()
    
    return jsonify({
        'success': True,
        'is_pinned': message.is_pinned
    })


@app.route('/api/forum/message/<int:message_id>', methods=['DELETE'])
@login_required
def delete_forum_message(message_id):
    """Delete (soft) a forum message - own messages or admin"""
    from models import ForumMessage, UserRole
    
    message = ForumMessage.query.get(message_id)
    if not message:
        return jsonify({'error': 'Message not found'}), 404
    
    # Check permission: own message or admin
    is_admin = current_user.role == UserRole.ADMIN
    if message.user_id != current_user.id and not is_admin:
        return jsonify({'error': 'Unauthorized'}), 403
    
    # Delete Cloudinary image if present
    if message.image_public_id:
        try:
            cloudinary.uploader.destroy(message.image_public_id)
        except Exception as e:
            # Log but don't fail the delete operation
            logger.warning(f"Failed to delete Cloudinary image {message.image_public_id}: {e}")
    
    message.is_deleted = True
    message.image_url = None
    message.image_thumbnail_url = None
    message.image_public_id = None
    db.session.commit()
    
    return jsonify({'success': True, 'message': 'Message deleted'})


@app.route('/api/forum/message/<int:message_id>/flag', methods=['POST'])
@login_required
def flag_forum_message(message_id):
    """Flag a forum message for moderation"""
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid or missing JSON data'}), 400
    
    reason = data.get('reason', '').strip()
    if not reason or reason not in ['spam', 'inappropriate', 'incorrect', 'other']:
        return jsonify({'error': 'Invalid flag reason'}), 400
    
    details = data.get('details', '').strip()[:500]  # Limit to 500 chars
    
    message = ForumMessage.query.get(message_id)
    if not message or message.is_deleted:
        return jsonify({'error': 'Message not found'}), 404
    
    # Can't flag your own message
    if message.user_id == current_user.id:
        return jsonify({'error': 'Cannot flag your own message'}), 400
    
    # Check if already flagged by this user
    existing_flag = ForumMessageFlag.query.filter_by(
        message_id=message_id,
        user_id=current_user.id
    ).first()
    
    if existing_flag:
        return jsonify({'error': 'You have already flagged this message'}), 400
    
    # Create flag
    flag = ForumMessageFlag(
        message_id=message_id,
        user_id=current_user.id,
        reason=reason,
        details=details if details else None
    )
    db.session.add(flag)
    
    # Update flag count on message
    message.flag_count = (message.flag_count or 0) + 1
    
    db.session.commit()
    
    return jsonify({
        'success': True,
        'message': 'Message flagged for review',
        'flag_count': message.flag_count
    })


@app.route('/api/forum/upload-image', methods=['POST'])
@login_required
def upload_forum_image():
    """Upload an image to Cloudinary for forum messages"""
    if 'image' not in request.files:
        return jsonify({'error': 'No image provided'}), 400
    
    file = request.files['image']
    
    if not file or not file.filename:
        return jsonify({'error': 'No image selected'}), 400
    
    # Validate file type (content-type header)
    allowed_types = ['image/jpeg', 'image/jpg', 'image/png', 'image/gif', 'image/webp']
    if file.content_type not in allowed_types:
        return jsonify({'error': 'Invalid image type. Allowed: jpg, png, gif, webp'}), 400

    # Validate magic bytes (defense-in-depth — content-type is spoofable)
    detected_mime = _validate_image_magic(file)
    if not detected_mime:
        return jsonify({'error': 'File content does not match an allowed image format'}), 400

    # Check file size (read into memory to check, max 2MB)
    file_data = file.read()
    if len(file_data) > 2 * 1024 * 1024:
        return jsonify({'error': 'Image too large (max 2MB)'}), 400

    # Strip EXIF metadata (GPS, device info) before upload
    import io as _io
    file_data = _strip_exif(_io.BytesIO(file_data)).read()

    # Check if Cloudinary is configured
    if not os.environ.get('CLOUDINARY_CLOUD_NAME'):
        return jsonify({'error': 'Image upload not configured'}), 500

    try:
        # Upload to Cloudinary with auto-thumbnail
        result = cloudinary.uploader.upload(
            file_data,
            folder='frcr_revision/frcr_forum',
            transformation=[{'width': 800, 'crop': 'limit'}],  # Limit size
            eager=[{'width': 80, 'height': 80, 'crop': 'fill'}]  # Generate thumbnail
        )
        
        thumbnail_url = result.get('eager', [{}])[0].get('secure_url', result['secure_url'])
        
        return jsonify({
            'success': True,
            'image_url': result['secure_url'],
            'thumbnail_url': thumbnail_url,
            'public_id': result['public_id']
        })
    except Exception as e:
        return jsonify({'error': f'Upload failed: {str(e)}'}), 500


# ==================== ADMIN FORUM MANAGEMENT ENDPOINTS ====================

@app.route('/api/admin/forum/messages', methods=['GET'])
@login_required
def admin_get_forum_messages():
    """Get all forum messages with filters (admin only)"""
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    # Query parameters
    case_id = request.args.get('case_id', type=int)
    flagged_only = request.args.get('flagged_only', 'false').lower() == 'true'
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)
    
    query = ForumMessage.query.filter_by(is_deleted=False)
    
    if case_id:
        query = query.filter_by(case_id=case_id)
    
    if flagged_only:
        query = query.filter(ForumMessage.flag_count > 0)
    
    # Order by flag count desc, then created_at desc
    query = query.order_by(ForumMessage.flag_count.desc(), ForumMessage.created_at.desc())
    
    # Paginate
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    messages = pagination.items
    
    result = []
    for msg in messages:
        # Get case info
        case = Case.query.get(msg.case_id)
        case_number = case.case_number if case else 'Unknown'
        
        # Get author info
        author = User.query.get(msg.user_id)
        author_name = author.get_display_name() if author else 'Unknown'
        
        # Get flags for this message
        flags = ForumMessageFlag.query.filter_by(message_id=msg.id, is_resolved=False).all()
        flag_details = [{
            'id': f.id,
            'reason': f.reason,
            'details': f.details,
            'created_at': f.created_at.isoformat(),
            'flagger_name': User.query.get(f.user_id).get_display_name() if User.query.get(f.user_id) else 'Unknown'
        } for f in flags]
        
        result.append({
            'id': msg.id,
            'case_id': msg.case_id,
            'case_number': case_number,
            'content': msg.content[:200] + '...' if len(msg.content) > 200 else msg.content,
            'full_content': msg.content,
            'author_id': msg.user_id,
            'author_name': author_name,
            'vote_score': msg.vote_score,
            'is_pinned': msg.is_pinned,
            'flag_count': msg.flag_count or 0,
            'flags': flag_details,
            'image_url': msg.image_url,
            'image_thumbnail_url': msg.image_thumbnail_url,
            'created_at': msg.created_at.isoformat()
        })
    
    # Get total flagged messages count (for badge display regardless of current filter)
    total_flagged = ForumMessage.query.filter(
        ForumMessage.is_deleted == False,
        ForumMessage.flag_count > 0
    ).count()
    
    return jsonify({
        'success': True,
        'messages': result,
        'total': pagination.total,
        'total_flagged': total_flagged,
        'pages': pagination.pages,
        'current_page': page
    })


@app.route('/api/admin/forum/flagged', methods=['GET'])
@login_required
def admin_get_flagged_messages():
    """Get only flagged forum messages (admin only)"""
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    # Get messages with unresolved flags
    messages = ForumMessage.query.filter(
        ForumMessage.is_deleted == False,
        ForumMessage.flag_count > 0
    ).order_by(ForumMessage.flag_count.desc(), ForumMessage.created_at.desc()).all()
    
    result = []
    for msg in messages:
        case = Case.query.get(msg.case_id)
        author = User.query.get(msg.user_id)
        
        flags = ForumMessageFlag.query.filter_by(message_id=msg.id, is_resolved=False).all()
        flag_details = [{
            'id': f.id,
            'reason': f.reason,
            'details': f.details,
            'created_at': f.created_at.isoformat()
        } for f in flags]
        
        result.append({
            'id': msg.id,
            'case_id': msg.case_id,
            'case_number': case.case_number if case else 'Unknown',
            'content': msg.content,
            'author_name': author.get_display_name() if author else 'Unknown',
            'vote_score': msg.vote_score,
            'is_pinned': msg.is_pinned,
            'flag_count': msg.flag_count or 0,
            'flags': flag_details,
            'created_at': msg.created_at.isoformat()
        })
    
    return jsonify({
        'success': True,
        'messages': result,
        'total': len(result),
        'total_flagged': len(result)  # Same as total for this endpoint
    })


@app.route('/api/admin/forum/flag/<int:flag_id>/resolve', methods=['POST'])
@login_required
def admin_resolve_flag(flag_id):
    """Resolve (dismiss) a flag on a forum message (admin only)"""
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    data = request.get_json() or {}
    resolution_notes = data.get('notes', '').strip()[:500]
    
    flag = ForumMessageFlag.query.get(flag_id)
    if not flag:
        return jsonify({'error': 'Flag not found'}), 404
    
    # Get current unresolved count BEFORE marking as resolved (to avoid off-by-one error)
    message = ForumMessage.query.get(flag.message_id)
    current_unresolved = ForumMessageFlag.query.filter_by(
        message_id=flag.message_id,
        is_resolved=False
    ).count() if message else 0
    
    flag.is_resolved = True
    flag.resolved_by_user_id = current_user.id
    flag.resolved_at = datetime.utcnow()
    flag.resolution_notes = resolution_notes if resolution_notes else None
    
    # Update flag count on message (subtract 1 since we just resolved this flag)
    if message:
        message.flag_count = max(0, current_unresolved - 1)
    
    db.session.commit()
    
    return jsonify({
        'success': True,
        'message': 'Flag resolved',
        'remaining_flags': message.flag_count if message else 0
    })


@app.route('/api/admin/forum/message/<int:message_id>/resolve-all-flags', methods=['POST'])
@login_required
def admin_resolve_all_flags(message_id):
    """Resolve all flags on a forum message (admin only)"""
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    data = request.get_json() or {}
    resolution_notes = data.get('notes', '').strip()[:500]
    
    message = ForumMessage.query.get(message_id)
    if not message:
        return jsonify({'error': 'Message not found'}), 404
    
    # Resolve all unresolved flags
    flags = ForumMessageFlag.query.filter_by(message_id=message_id, is_resolved=False).all()
    for flag in flags:
        flag.is_resolved = True
        flag.resolved_by_user_id = current_user.id
        flag.resolved_at = datetime.utcnow()
        flag.resolution_notes = resolution_notes if resolution_notes else None
    
    message.flag_count = 0
    db.session.commit()
    
    return jsonify({
        'success': True,
        'message': f'Resolved {len(flags)} flag(s)',
        'resolved_count': len(flags)
    })


# ==================== ADMIN ENDPOINTS ====================

@app.route('/api/admin/migrate-db', methods=['POST'])
def migrate_db():
    """Create database tables if they don't exist"""
    try:
        logger.info("Running database migration...")
        db.create_all()
        logger.info("Database migration complete")
        return jsonify({'success': True, 'message': 'Database tables created'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/health', methods=['GET'])
def health_check():
    """Health check endpoint for monitoring and uptime checks."""
    health = {'status': 'ok', 'app': 'RadInsights'}
    try:
        db.session.execute(db.text('SELECT 1'))
        health['database'] = 'ok'
    except Exception as e:
        health['status'] = 'degraded'
        health['database'] = 'error'
        logger.error(f"Health check DB error: {e}")
    return jsonify(health), 200 if health['status'] == 'ok' else 503


@app.route('/robots.txt', methods=['GET'])
def robots_txt():
    """Serve robots.txt to prevent search engines crawling admin/API routes."""
    content = """User-agent: *
Crawl-delay: 10
Allow: /
Allow: /case-library
Allow: /case-library/
Allow: /reporting-algorithms
Allow: /reporting-template/
Allow: /reporting-templates
Allow: /radiology-template/view/
Allow: /incidental-findings/
Allow: /knowledge-hub
Allow: /anatomy-snippets/
Allow: /contrast-reaction-card
Allow: /vetting-essentials
Allow: /radiology-protocols
Allow: /radiology-protocols/view/
Allow: /paediatric-ct-protocols
Allow: /osce-radiology-guide
Disallow: /api/
Disallow: /auth/
Disallow: /admin/
Disallow: /stripe/
Disallow: /incidental-findings/admin/
Disallow: /incidental-findings/embed/
Disallow: /on-call-helper/admin/
Disallow: /api/admin/
Disallow: /api/backup/
Disallow: /health
Disallow: /dashboard
Disallow: /study
Disallow: /practice
Disallow: /modules
Disallow: /cases
Disallow: /case-list
Disallow: /view-case/
Disallow: /revision/
Disallow: /suggest-case
Disallow: /notion/
Disallow: /smart-reporter

User-agent: AhrefsBot
Disallow: /

User-agent: SemrushBot
Disallow: /

User-agent: MJ12bot
Disallow: /

User-agent: DotBot
Disallow: /

User-agent: BLEXBot
Disallow: /

User-agent: PetalBot
Disallow: /

User-agent: YandexBot
Disallow: /

User-agent: Bytespider
Disallow: /

User-agent: GPTBot
Disallow: /

User-agent: ClaudeBot
Disallow: /

User-agent: CCBot
Disallow: /

User-agent: Googlebot
Crawl-delay: 10

User-agent: Bingbot
Crawl-delay: 10

Sitemap: https://www.radinsights.xyz/sitemap.xml
"""
    return content, 200, {'Content-Type': 'text/plain'}


@app.route('/sitemap.xml', methods=['GET'])
def sitemap_xml():
    """Generate dynamic sitemap including all public content with <lastmod> dates."""
    from models import TNMCalculatorContent, ReportingAlgorithm, RadiologyTemplate, IncidentalFindingCalculator, ClinicalProtocol, Case, CaseStatus, RadiologyPearl, LearningQuestion

    def _lastmod(item):
        """Return best available timestamp as YYYY-MM-DD string, or None."""
        dt = getattr(item, 'updated_at', None) or getattr(item, 'created_at', None)
        return dt.strftime('%Y-%m-%d') if dt else None

    # (url, priority, changefreq, lastmod)
    pages = []
    # Track latest dates per browse page so index pages get lastmod too
    browse_dates = {}

    # Static pages — lastmod filled in from browse_dates after DB queries
    BASE = 'https://www.radinsights.xyz'
    static_pages = [
        (f'{BASE}/', '1.0', 'weekly'),
        (f'{BASE}/pricing', '0.9', 'monthly'),
        (f'{BASE}/about', '0.7', 'monthly'),
        (f'{BASE}/tnm-calculator/', '0.9', 'weekly'),          # trailing slash (Flask 308 without)
        (f'{BASE}/essential-tnm-concepts', '0.6', 'monthly'),
        # /my-notes removed — auth-gated (302 to login); GSC flags it as "page with redirect"
        (f'{BASE}/knowledge-hub', '0.8', 'weekly'),
        (f'{BASE}/case-library', '0.8', 'weekly'),
        (f'{BASE}/reporting-algorithms', '0.8', 'weekly'),
        (f'{BASE}/reporting-templates', '0.7', 'weekly'),
        (f'{BASE}/incidental-findings/', '0.8', 'weekly'),     # trailing slash (Flask 308 without)
        # /radiology-pearls removed — 301 redirects to /knowledge-hub (already listed)
        (f'{BASE}/radiology-protocols', '0.7', 'weekly'),
        (f'{BASE}/contrast-reaction-card', '0.8', 'monthly'),
        (f'{BASE}/vetting-essentials', '0.8', 'monthly'),
        (f'{BASE}/paediatric-ct-protocols', '0.8', 'monthly'),
        (f'{BASE}/osce-radiology-guide', '0.8', 'monthly'),
        # /learn/sba and /learn/viva removed — require login (302 to /auth/login)
        (f'{BASE}/privacy-policy', '0.3', 'yearly'),
        (f'{BASE}/terms-of-use', '0.3', 'yearly'),
        (f'{BASE}/trust-and-accuracy', '0.4', 'monthly'),
    ]

    def _track_browse(browse_url, items):
        """Track the most recent date among items for a browse page."""
        for item in items:
            dt = getattr(item, 'updated_at', None) or getattr(item, 'created_at', None)
            if dt and (browse_url not in browse_dates or dt > browse_dates[browse_url]):
                browse_dates[browse_url] = dt

    try:
        # Published Cases (public case library) — lightweight: only id + dates
        published_cases = Case.query.filter_by(status=CaseStatus.PUBLISHED).with_entities(
            Case.id, Case.updated_at, Case.created_at).all()
        _track_browse(f'{BASE}/case-library', published_cases)
        for case in published_cases:
            pages.append((f'{BASE}/case-library/{case.id}', '0.6', 'monthly', _lastmod(case)))

        # TNM Calculators (dynamic from DB)
        calculators = TNMCalculatorContent.query.filter_by(is_available=True).with_entities(
            TNMCalculatorContent.slug, TNMCalculatorContent.updated_at, TNMCalculatorContent.created_at).all()
        _track_browse(f'{BASE}/tnm-calculator', calculators)
        for calc in calculators:
            if calc.slug:
                pages.append((f'{BASE}/tnm-calculator/{calc.slug}', '0.7', 'monthly', _lastmod(calc)))

        # Reporting Algorithms (admin-verified only)
        algorithms = ReportingAlgorithm.query.filter_by(origin='admin', is_available=True).with_entities(
            ReportingAlgorithm.slug, ReportingAlgorithm.updated_at, ReportingAlgorithm.created_at).all()
        _track_browse(f'{BASE}/reporting-algorithms', algorithms)
        for algo in algorithms:
            pages.append((f'{BASE}/reporting-template/{algo.slug}', '0.6', 'monthly', _lastmod(algo)))

        # Radiology Templates (admin, available)
        rad_templates = RadiologyTemplate.query.filter_by(is_available=True).with_entities(
            RadiologyTemplate.id, RadiologyTemplate.updated_at, RadiologyTemplate.created_at).all()
        _track_browse(f'{BASE}/reporting-templates', rad_templates)
        for t in rad_templates:
            pages.append((f'{BASE}/radiology-template/view/{t.id}', '0.5', 'monthly', _lastmod(t)))

        # Radiology Tools (published)
        tools = IncidentalFindingCalculator.query.filter_by(is_available=True).with_entities(
            IncidentalFindingCalculator.slug, IncidentalFindingCalculator.updated_at, IncidentalFindingCalculator.created_at).all()
        _track_browse(f'{BASE}/incidental-findings', tools)
        for tool in tools:
            if tool.slug:
                pages.append((f'{BASE}/incidental-findings/{tool.slug}', '0.6', 'monthly', _lastmod(tool)))


        # Clinical Protocols (published)
        protocols = ClinicalProtocol.query.filter_by(is_published=True).with_entities(
            ClinicalProtocol.id, ClinicalProtocol.updated_at, ClinicalProtocol.created_at).all()
        _track_browse(f'{BASE}/radiology-protocols', protocols)
        for proto in protocols:
            pages.append((f'{BASE}/radiology-protocols/view/{proto.id}', '0.5', 'monthly', _lastmod(proto)))

        # Anatomy Snippets (published) — browse page is /knowledge-hub
        snippets = ReportingAlgorithm.query.filter_by(origin='anatomy_cache', is_available=True).with_entities(
            ReportingAlgorithm.slug, ReportingAlgorithm.updated_at, ReportingAlgorithm.created_at).all()
        _track_browse(f'{BASE}/knowledge-hub', snippets)
        for s in snippets:
            pages.append((f'{BASE}/anatomy-snippets/{s.slug}', '0.5', 'monthly', _lastmod(s)))

        # Radiology Pearls (verified) — no individual URLs, just update browse page
        pearls = RadiologyPearl.query.filter_by(is_verified=True).with_entities(
            RadiologyPearl.id, RadiologyPearl.updated_at, RadiologyPearl.created_at).all()
        _track_browse(f'{BASE}/radiology-pearls', pearls)

        # Learning Questions (SBA/Viva)
        lqs = LearningQuestion.query.with_entities(
            LearningQuestion.id, LearningQuestion.question_type,
            LearningQuestion.updated_at, LearningQuestion.created_at).all()
        sba_lqs = [lq for lq in lqs if lq.question_type == 'sba']
        viva_lqs = [lq for lq in lqs if lq.question_type == 'viva']
        _track_browse(f'{BASE}/learn/sba', sba_lqs)
        _track_browse(f'{BASE}/learn/viva', viva_lqs)
        for lq in lqs:
            route = 'sba' if lq.question_type == 'sba' else 'viva'
            pages.append((f'{BASE}/learn/{route}/{lq.id}', '0.4', 'monthly', _lastmod(lq)))
    except Exception as e:
        logger.error(f"Sitemap DB query error: {e}")

    # Build XML
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n'
    xml += '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'

    # Static/browse pages — inject lastmod from browse_dates where available
    for url, priority, changefreq in static_pages:
        lastmod = browse_dates.get(url)
        lastmod_str = lastmod.strftime('%Y-%m-%d') if lastmod else None
        xml += f'  <url>\n    <loc>{url}</loc>\n    <priority>{priority}</priority>\n    <changefreq>{changefreq}</changefreq>\n'
        if lastmod_str:
            xml += f'    <lastmod>{lastmod_str}</lastmod>\n'
        xml += '  </url>\n'

    # Dynamic content pages
    for url, priority, changefreq, lastmod in pages:
        xml += f'  <url>\n    <loc>{url}</loc>\n    <priority>{priority}</priority>\n    <changefreq>{changefreq}</changefreq>\n'
        if lastmod:
            xml += f'    <lastmod>{lastmod}</lastmod>\n'
        xml += '  </url>\n'

    xml += '</urlset>'

    return Response(xml, status=200, mimetype='application/xml', headers={
        'Cache-Control': 'public, max-age=3600, s-maxage=86400'
    })


@app.errorhandler(404)
def page_not_found(e):
    """Branded 404 error page."""
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Not found'}), 404
    return render_template('errors/404.html'), 404


@app.errorhandler(403)
def access_denied(e):
    """Branded 403 error page."""
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Access denied'}), 403
    return render_template('errors/403.html'), 403


@app.errorhandler(500)
def internal_server_error(e):
    """Branded 500 error page."""
    if request.path.startswith('/api/'):
        return jsonify({'error': 'Internal server error'}), 500
    return render_template('errors/500.html'), 500


@app.errorhandler(413)
def request_entity_too_large(e):
    """Return JSON for 413 so upload UI can show a helpful message."""
    return jsonify({
        'error': 'Upload too large. Limit is {}MB. Try fewer images per series or upload in batches.'.format(
            app.config.get('MAX_CONTENT_LENGTH', 0) // (1024 * 1024)
        )
    }), 413


if __name__ == '__main__':
    if sys.platform == 'darwin':
        show_macos_gatekeeper_popup()
    port = find_free_port(5000, 20)
    logger.info(f"Starting server on http://127.0.0.1:{port}")
    # Default to localhost only. Set DEV_BIND=lan to expose on the LAN
    # for mobile testing on the same Wi-Fi (uses 0.0.0.0).
    bind_host = '0.0.0.0' if os.getenv('DEV_BIND', '').lower() == 'lan' else '127.0.0.1'
    if bind_host == '0.0.0.0':
        logger.warning('DEV_BIND=lan — server is reachable on your LAN. Do NOT use on untrusted networks.')
    app.run(debug=True, host=bind_host, port=port)