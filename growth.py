"""
Growth helpers: sign-up attribution, admin-controlled growth settings,
optional email verification, bot classification, funnel + people lists.

Storage is two tables created lazily by ensure_growth_tables()
(no new columns on "user"):
  growth_signup_source  one row per user: first-touch attribution + verification
  growth_setting        key -> JSON value, admin-editable

Safety rules (signup / login / AI paths must never fail closed):
  * Every public helper catches its own exceptions and returns a safe default.
  * Helpers NEVER call db.session.rollback() on the caller's session, so a
    caller's pending work (e.g. the monthly usage reset in
    _check_ai_rate_limit) is never thrown away.
  * Reads of growth tables use a separate engine connection.
  * Writes that may sit next to the caller's uncommitted rows (sign-up source,
    verify token) run inside a SAVEPOINT on the caller's session
    (db.session.begin_nested()), then commit the session. A failed statement
    only rolls back its own savepoint.
  * Settings writes use their own engine transaction.
"""
import copy
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, date
from urllib.parse import urlparse

from sqlalchemy import text

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

SETTINGS_DEFAULTS = {
    'trial_days': 7,
    'free_trial_sr': 10,
    'free_trial_radiq': 5,
    'free_post_trial_sr': 2,
    'free_post_trial_radiq': 1,
    'plan_buttons_to': 'trial',
    'require_email_verification': False,
    'blocked_email_domains': [],
    'site_banner': {'enabled': False, 'text': '', 'link': ''},
    'welcome_banner_text': ('Your 7-day free trial has started. Paste a draft report below '
                            'and click Finalize to see what Smart Reporter does: no card needed.'),
}

SETTINGS_SCHEMA = {
    'trial_days': {'type': 'int', 'min': 1, 'max': 60,
                   'label': 'Free trial length (days)'},
    'free_trial_sr': {'type': 'int', 'min': 0, 'max': 200,
                      'label': 'Smart Reporter actions during trial'},
    'free_trial_radiq': {'type': 'int', 'min': 0, 'max': 100,
                         'label': 'RadIQ queries during trial'},
    'free_post_trial_sr': {'type': 'int', 'min': 0, 'max': 50,
                           'label': 'Smart Reporter actions per month after trial'},
    'free_post_trial_radiq': {'type': 'int', 'min': 0, 'max': 50,
                              'label': 'RadIQ queries per month after trial'},
    'plan_buttons_to': {'type': 'choice', 'choices': ['trial', 'checkout'],
                        'label': 'New sign-ups from a plan link go to'},
    'require_email_verification': {'type': 'bool',
                                   'label': 'Email sign-ups must verify before using AI tools'},
    'blocked_email_domains': {'type': 'domain_list', 'max_items': 500,
                              'label': 'Blocked email domains'},
    'site_banner': {'type': 'banner', 'max_text': 300, 'max_link': 500,
                    'label': 'Site-wide announcement banner'},
    'welcome_banner_text': {'type': 'text', 'max': 500,
                            'label': 'Welcome banner text (Smart Reporter, first visit)'},
}

_CACHE_TTL = 60.0
_settings_cache = {'values': None, 'ts': 0.0}

_DOMAIN_RE = re.compile(r'^(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$')
_BOT_LOCAL_RE = re.compile(r'^[a-z]+\d{4,}$')
_TOKEN_RE = re.compile(r'^[A-Za-z0-9_\-]{20,64}$')

LINKS = {
    'vercel_analytics': 'https://vercel.com/visit-wwws-projects/frcr-revision/analytics',
    'stripe_promos': 'https://dashboard.stripe.com/coupons',
    'search_console': 'https://search.google.com/search-console',
}
STRIPE_DASHBOARD_URL = 'https://dashboard.stripe.com/subscriptions'


def _db():
    from models import db
    return db


# ---------------------------------------------------------------------------
# Tables
# ---------------------------------------------------------------------------

_tables_state = {'ok': False, 'next_try': 0.0}

_DDL_SETTING = """
CREATE TABLE IF NOT EXISTS growth_setting (
    key VARCHAR(64) PRIMARY KEY,
    value TEXT,
    updated_at TIMESTAMP,
    updated_by INTEGER NULL
)"""

_DDL_SOURCE = """
CREATE TABLE IF NOT EXISTS growth_signup_source (
    user_id INTEGER PRIMARY KEY REFERENCES "user"(id) ON DELETE CASCADE,
    utm_source VARCHAR(100),
    utm_medium VARCHAR(100),
    utm_campaign VARCHAR(150),
    referrer_host VARCHAR(255),
    landing_path VARCHAR(255),
    method VARCHAR(20),
    email_verified_at TIMESTAMP NULL,
    verify_token VARCHAR(64) NULL,
    created_at TIMESTAMP
)"""

_DDL_TOKEN_IDX = ('CREATE INDEX IF NOT EXISTS ix_growth_signup_source_verify_token '
                  'ON growth_signup_source (verify_token)')


def _tables_exist(conn):
    try:
        conn.execute(text('SELECT 1 FROM growth_setting WHERE 1=0'))
        conn.execute(text('SELECT 1 FROM growth_signup_source WHERE 1=0'))
        return True
    except Exception:
        return False


def ensure_growth_tables():
    """Create the two growth tables if missing. Runs once per process (cached).

    Uses its own engine connection (never the caller's session). Checks for
    existence first so the common case takes no locks; on Postgres the DDL
    runs with a short lock_timeout so it can never block a request for long
    (CREATE TABLE ... REFERENCES "user" needs a lock on "user"). Returns bool.
    """
    if _tables_state['ok']:
        return True
    now = time.time()
    if now < _tables_state['next_try']:
        return False
    try:
        engine = _db().engine
        with engine.connect() as conn:
            if _tables_exist(conn):
                _tables_state['ok'] = True
                return True
        is_pg = engine.dialect.name == 'postgresql'
        for ddl in (_DDL_SETTING, _DDL_SOURCE, _DDL_TOKEN_IDX):
            with engine.begin() as conn:
                if is_pg:
                    conn.execute(text("SET LOCAL lock_timeout = '2s'"))
                conn.execute(text(ddl))
        _tables_state['ok'] = True
        return True
    except Exception as e:
        logger.warning('[growth] ensure_growth_tables failed: %s', e)
        _tables_state['next_try'] = now + _CACHE_TTL
        return False


def _reset_tables_state():
    """Test hook: forget that tables were ensured."""
    _tables_state['ok'] = False
    _tables_state['next_try'] = 0.0


# ---------------------------------------------------------------------------
# Settings API
# ---------------------------------------------------------------------------

def clear_settings_cache():
    _settings_cache['values'] = None
    _settings_cache['ts'] = 0.0


def _load_settings_from_db():
    """Return {key: value} of valid stored settings. Raises on DB error."""
    out = {}
    if not ensure_growth_tables():
        raise RuntimeError('growth tables unavailable')
    with _db().engine.connect() as conn:
        rows = conn.execute(text('SELECT key, value FROM growth_setting')).fetchall()
    for k, v in rows:
        if k not in SETTINGS_SCHEMA:
            continue
        try:
            out[k] = validate_setting(k, json.loads(v))
        except Exception:
            continue  # corrupt row -> default
    return out


def _stored_settings():
    now = time.time()
    vals = _settings_cache['values']
    if vals is not None and now - _settings_cache['ts'] < _CACHE_TTL:
        return vals
    try:
        vals = _load_settings_from_db()
    except Exception as e:
        logger.warning('[growth] settings read failed, using defaults: %s', e)
        vals = {}
    _settings_cache['values'] = vals
    _settings_cache['ts'] = now
    return vals


def get_setting(key):
    """Value for key, or its default. 60 s in-process cache. Never raises."""
    default = copy.deepcopy(SETTINGS_DEFAULTS.get(key))
    try:
        vals = _stored_settings()
        if key in vals:
            return copy.deepcopy(vals[key])
    except Exception as e:
        logger.warning('[growth] get_setting(%s) failed: %s', key, e)
    return default


def all_settings():
    """Every setting (stored value or default). Never raises."""
    return {k: get_setting(k) for k in SETTINGS_DEFAULTS}


def _as_int(value):
    if isinstance(value, bool):
        raise ValueError('must be a whole number')
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != int(value):
            raise ValueError('must be a whole number')
        return int(value)
    if isinstance(value, str) and re.fullmatch(r'\s*-?\d+\s*', value):
        return int(value)
    raise ValueError('must be a whole number')


def _as_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ('true', 'false', '1', '0', 'on', 'off'):
        return value.strip().lower() in ('true', '1', 'on')
    raise ValueError('must be true or false')


def _clean_text(value, max_len):
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise ValueError('must be text')
    value = ''.join(ch for ch in value if ch == '\n' or ord(ch) >= 32).strip()
    if len(value) > max_len:
        raise ValueError(f'must be at most {max_len} characters')
    return value


def _clean_link(value, max_len):
    value = _clean_text(value, max_len)
    if value and not (value.startswith('https://') or (value.startswith('/') and not value.startswith('//'))):
        raise ValueError('link must start with https:// or / (a path on this site)')
    if any(c.isspace() for c in value):
        raise ValueError('link must not contain spaces')
    return value


def validate_setting(key, value):
    """Return the normalised value or raise ValueError with a human message."""
    schema = SETTINGS_SCHEMA.get(key)
    if schema is None:
        raise ValueError(f'unknown setting: {key}')
    t = schema['type']
    label = schema.get('label', key)
    try:
        if t == 'int':
            v = _as_int(value)
            if v < schema['min'] or v > schema['max']:
                raise ValueError(f"must be between {schema['min']} and {schema['max']}")
            return v
        if t == 'bool':
            return _as_bool(value)
        if t == 'choice':
            if value not in schema['choices']:
                raise ValueError('must be one of: ' + ', '.join(schema['choices']))
            return value
        if t == 'text':
            return _clean_text(value, schema['max'])
        if t == 'domain_list':
            if isinstance(value, str):
                items = re.split(r'[\s,;]+', value)
            elif isinstance(value, (list, tuple)):
                items = value
            else:
                raise ValueError('must be a list of domains')
            out = []
            for item in items:
                if not isinstance(item, str):
                    raise ValueError('must be a list of domains')
                d = item.strip().lower().lstrip('@').rstrip('.')
                if not d:
                    continue
                if not _DOMAIN_RE.match(d):
                    raise ValueError(f'"{d[:80]}" is not a valid domain')
                if d not in out:
                    out.append(d)
            if len(out) > schema['max_items']:
                raise ValueError(f"at most {schema['max_items']} domains")
            return out
        if t == 'banner':
            if not isinstance(value, dict):
                raise ValueError('must be an object with enabled, text, link')
            enabled = _as_bool(value.get('enabled', False))
            btext = _clean_text(value.get('text', ''), schema['max_text'])
            link = _clean_link(value.get('link', ''), schema['max_link'])
            if enabled and not btext:
                raise ValueError('banner text is required when the banner is enabled')
            return {'enabled': enabled, 'text': btext, 'link': link}
    except ValueError as e:
        raise ValueError(f'{label}: {e}')
    raise ValueError(f'unsupported setting type for {key}')


def set_setting(key, value, admin_id):
    """Validate and store a setting. value=None resets it to the default.

    Returns the normalised stored value (or the default after a reset).
    Raises ValueError on invalid input, RuntimeError if storage is unavailable.
    Uses its own engine transaction; clears the settings cache.
    """
    if key not in SETTINGS_SCHEMA:
        raise ValueError(f'unknown setting: {key}')
    reset = value is None
    norm = None if reset else validate_setting(key, value)
    if not ensure_growth_tables():
        raise RuntimeError('growth settings storage is unavailable')
    try:
        aid = int(admin_id) if admin_id is not None else None
    except (TypeError, ValueError):
        aid = None
    with _db().engine.begin() as conn:
        conn.execute(text('DELETE FROM growth_setting WHERE key = :k'), {'k': key})
        if not reset:
            conn.execute(
                text('INSERT INTO growth_setting (key, value, updated_at, updated_by) '
                     'VALUES (:k, :v, :t, :a)'),
                {'k': key, 'v': json.dumps(norm), 't': datetime.utcnow(), 'a': aid})
    clear_settings_cache()
    return copy.deepcopy(SETTINGS_DEFAULTS[key]) if reset else norm


# ---------------------------------------------------------------------------
# Attribution
# ---------------------------------------------------------------------------

_SOURCE_CAPS = {
    'utm_source': 100,
    'utm_medium': 100,
    'utm_campaign': 150,
    'referrer_host': 255,
    'landing_path': 255,
}


def _strip_ctrl(s):
    return ''.join(ch for ch in s if ord(ch) >= 32 and ord(ch) != 127).strip()


def _host_only(value):
    v = value.strip()
    if not v:
        return ''
    if '//' not in v:
        v = '//' + v
    try:
        host = urlparse(v).hostname or ''
    except ValueError:
        return ''
    host = host.lower().strip('.')
    if not re.fullmatch(r'[a-z0-9.\-]+', host or '-'):
        return ''
    return host


def _path_only(value):
    v = value.strip()
    if not v:
        return ''
    try:
        p = urlparse(v)
    except ValueError:
        return ''
    path = p.path or ''
    if not path.startswith('/'):
        path = '/' + path if path else ''
    return path


def clean_source(d):
    """Keep only allowed attribution keys; strip, cap, lowercase utm values,
    reduce referrer to its host and landing page to its path (no query)."""
    out = {}
    if not isinstance(d, dict):
        return out
    try:
        for k in ('utm_source', 'utm_medium', 'utm_campaign'):
            v = d.get(k)
            if isinstance(v, str):
                v = _strip_ctrl(v).lower()[:_SOURCE_CAPS[k]].strip()
                # Slug characters only: these values reach admin pages and the post-writer brief.
                v = re.sub(r'[^a-z0-9._-]+', '-', v).strip('-')
                if v:
                    out[k] = v
        ref = d.get('referrer_host')
        if not isinstance(ref, str) or not ref.strip():
            ref = d.get('referrer')
        if isinstance(ref, str):
            host = _host_only(_strip_ctrl(ref)[:2048])[:_SOURCE_CAPS['referrer_host']]
            if host:
                out['referrer_host'] = host
        lp = d.get('landing_path')
        if isinstance(lp, str):
            path = _path_only(_strip_ctrl(lp)[:2048])[:_SOURCE_CAPS['landing_path']]
            if path:
                out['landing_path'] = path
    except Exception as e:
        logger.warning('[growth] clean_source failed: %s', e)
    return out


def _normalise_method(method):
    m = (method or '').strip().lower() if isinstance(method, str) else ''
    return m if m in ('email', 'google') else 'email'


def record_signup_source(user_id, method, source_dict):
    """Store first-touch attribution for a new user. Never raises.

    Runs in a SAVEPOINT on the caller's session and then commits the session
    (so it should be called after the user row is added/committed). If a row
    already exists it is kept (first touch wins). Google sign-ups are stored
    as already email-verified.
    """
    try:
        if not user_id or not ensure_growth_tables():
            return None
        src = clean_source(source_dict or {})
        m = _normalise_method(method)
        now = datetime.utcnow()
        db = _db()
        try:
            with db.session.begin_nested():
                exists = db.session.execute(
                    text('SELECT 1 FROM growth_signup_source WHERE user_id = :u'),
                    {'u': int(user_id)}).first()
                if not exists:
                    db.session.execute(
                        text('INSERT INTO growth_signup_source (user_id, utm_source, utm_medium, '
                             'utm_campaign, referrer_host, landing_path, method, email_verified_at, '
                             'verify_token, created_at) VALUES (:u, :s, :m, :c, :r, :l, :meth, :v, NULL, :t)'),
                        {'u': int(user_id), 's': src.get('utm_source'), 'm': src.get('utm_medium'),
                         'c': src.get('utm_campaign'), 'r': src.get('referrer_host'),
                         'l': src.get('landing_path'), 'meth': m,
                         'v': now if m == 'google' else None, 't': now})
            db.session.commit()
        except Exception as e:
            logger.warning('[growth] record_signup_source write failed: %s', e)
    except Exception as e:
        logger.warning('[growth] record_signup_source failed: %s', e)
    return None


def _email_domain(email):
    if not isinstance(email, str) or '@' not in email:
        return ''
    return email.rsplit('@', 1)[1].strip().lower().rstrip('.')


def _domain_in(domain, blocked):
    if not domain:
        return False
    for b in blocked or []:
        if domain == b or domain.endswith('.' + b):
            return True
    return False


def is_domain_blocked(email):
    """True if the email's domain (or a parent domain) is in the blocked list. Never raises."""
    try:
        blocked = get_setting('blocked_email_domains') or []
        return _domain_in(_email_domain(email), blocked)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Email verification
# ---------------------------------------------------------------------------

def _source_row(user_id):
    """(method, email_verified_at, verify_token) via a separate connection, or None."""
    with _db().engine.connect() as conn:
        return conn.execute(
            text('SELECT method, email_verified_at, verify_token FROM growth_signup_source '
                 'WHERE user_id = :u'), {'u': int(user_id)}).first()


def needs_email_verification(user):
    """True only if the setting is on AND the user signed up by email AND has
    not verified. Google users, users without a source row, any error -> False."""
    try:
        if not get_setting('require_email_verification'):
            return False
        uid = getattr(user, 'id', None)
        if not uid or not ensure_growth_tables():
            return False
        row = _source_row(uid)
        if row is None:
            return False
        method, verified_at = row[0], row[1]
        return (method or '') == 'email' and verified_at is None
    except Exception as e:
        logger.warning('[growth] needs_email_verification failed: %s', e)
        return False


def reset_email_verification(user_id):
    """The user's address changed: mark it unverified again (method 'email') and clear
    any old token. SAVEPOINT + session commit, like record_signup_source, so it commits
    together with the caller's pending email change. Never raises; True if written."""
    try:
        if not user_id or not ensure_growth_tables():
            return False
        db = _db()
        try:
            with db.session.begin_nested():
                exists = db.session.execute(
                    text('SELECT 1 FROM growth_signup_source WHERE user_id = :u'), {'u': int(user_id)}).first()
                if exists:
                    db.session.execute(
                        text("UPDATE growth_signup_source SET method = 'email', email_verified_at = NULL, "
                             "verify_token = NULL WHERE user_id = :u"), {'u': int(user_id)})
                else:
                    db.session.execute(
                        text("INSERT INTO growth_signup_source (user_id, method, created_at) "
                             "VALUES (:u, 'email', :t)"), {'u': int(user_id), 't': datetime.utcnow()})
            db.session.commit()
            return True
        except Exception as e:
            logger.warning('[growth] reset_email_verification write failed: %s', e)
    except Exception as e:
        logger.warning('[growth] reset_email_verification failed: %s', e)
    return False


def create_verify_token(user_id):
    """Create (or replace) the user's verification token. Returns it, or None.

    Creates an 'email' source row if the user has none. SAVEPOINT + session
    commit, like record_signup_source.
    """
    try:
        if not user_id or not ensure_growth_tables():
            return None
        token = secrets.token_urlsafe(32)  # 43 chars
        db = _db()
        with db.session.begin_nested():
            res = db.session.execute(
                text('UPDATE growth_signup_source SET verify_token = :tok WHERE user_id = :u'),
                {'tok': token, 'u': int(user_id)})
            if not res.rowcount:
                db.session.execute(
                    text('INSERT INTO growth_signup_source (user_id, method, verify_token, created_at) '
                         'VALUES (:u, :m, :tok, :t)'),
                    {'u': int(user_id), 'm': 'email', 'tok': token, 't': datetime.utcnow()})
        db.session.commit()
        return token
    except Exception as e:
        logger.warning('[growth] create_verify_token failed: %s', e)
        return None


def verify_email_token(token):
    """Mark the token's user as verified and clear the token. Returns user_id or None."""
    try:
        if not isinstance(token, str) or not _TOKEN_RE.match(token):
            return None
        if not ensure_growth_tables():
            return None
        db = _db()
        with db.session.begin_nested():
            row = db.session.execute(
                text('SELECT user_id FROM growth_signup_source WHERE verify_token = :tok'),
                {'tok': token}).first()
            if row is None:
                return None
            uid = int(row[0])
            db.session.execute(
                text('UPDATE growth_signup_source SET email_verified_at = :t, verify_token = NULL '
                     'WHERE user_id = :u'), {'t': datetime.utcnow(), 'u': uid})
        db.session.commit()
        return uid
    except Exception as e:
        logger.warning('[growth] verify_email_token failed: %s', e)
        return None


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def _get(row, name, default=None):
    if isinstance(row, dict):
        return row.get(name, default)
    return getattr(row, name, default)


def classify_user(row, blocked_domains=None):
    """'real' | 'likely_bot' | 'unknown' from behaviour only.

    row: dict or object with email, full_name, created_at, last_login, used_ai.
    likely_bot = never returned (no login, or last login within 10 min of
                 sign-up) AND no AI use AND (local part letters + >=4 digits
                 OR domain blocked OR name has no letters)
    real       = logged in on a later calendar day, or used an AI tool
    """
    try:
        created = _get(row, 'created_at')
        last = _get(row, 'last_login')
        used_ai = bool(_get(row, 'used_ai', False))
        if used_ai:
            return 'real'
        if created and last and last.date() > created.date():
            return 'real'
        never_returned = last is None or created is None or last <= created + timedelta(minutes=10)
        if never_returned:
            email = (_get(row, 'email') or '').strip().lower()
            local = email.split('@', 1)[0] if '@' in email else email
            name = _get(row, 'full_name') or ''
            if blocked_domains is None:
                blocked_domains = get_setting('blocked_email_domains') or []
            if (_BOT_LOCAL_RE.match(local)
                    or _domain_in(_email_domain(email), blocked_domains)
                    or not any(ch.isalpha() for ch in name)):
                return 'likely_bot'
        return 'unknown'
    except Exception:
        return 'unknown'


# ---------------------------------------------------------------------------
# Funnel / people
# ---------------------------------------------------------------------------

def _is_admin_row(r):
    from models import UserRole
    role = r.role
    role_val = getattr(role, 'value', role)
    return (role == UserRole.ADMIN or str(role_val).lower() == 'admin'
            or bool(r.is_admin) or bool(r.is_superadmin))


def _load_people():
    """Non-admin, non-deleted users as dicts, plus AI usage and attribution.
    Uses its own Session/connection (never the caller's session)."""
    from sqlalchemy import func
    from sqlalchemy.orm import Session
    from models import User, AIAuditLog
    db = _db()
    with Session(db.engine) as s:
        rows = s.query(
            User.id, User.email, User.full_name, User.created_at, User.last_login,
            User.subscription_tier, User.trial_started_at, User.sr_usage_month,
            User.usage_reset_date, User.stripe_customer_id, User.google_id,
            User.role, User.is_admin, User.is_superadmin, User.is_deleted,
        ).all()
        ai_counts = dict(s.query(AIAuditLog.user_id, func.count(AIAuditLog.id))
                         .filter(AIAuditLog.user_id.isnot(None))
                         .group_by(AIAuditLog.user_id).all())
    sources = {}
    if ensure_growth_tables():
        try:
            with db.engine.connect() as conn:
                for r in conn.execute(text(
                        'SELECT user_id, utm_source, utm_campaign, referrer_host, method '
                        'FROM growth_signup_source')).fetchall():
                    sources[int(r[0])] = {'utm_source': r[1], 'utm_campaign': r[2],
                                          'referrer_host': r[3], 'method': r[4]}
        except Exception as e:
            logger.warning('[growth] source read failed: %s', e)
    people = []
    for r in rows:
        if r.is_deleted or _is_admin_row(r):
            continue
        src = sources.get(int(r.id))
        if src is None:
            source_label, campaign = '(not recorded)', ''
            method = 'google' if r.google_id else None
        else:
            source_label = src['utm_source'] or src['referrer_host'] or '(direct)'
            campaign = src['utm_campaign'] or ''
            method = src['method']
        people.append({
            'id': int(r.id), 'email': r.email, 'full_name': r.full_name,
            'created_at': r.created_at, 'last_login': r.last_login,
            'tier': (r.subscription_tier or 'free'), 'trial_started_at': r.trial_started_at,
            'sr_usage_month': r.sr_usage_month or 0, 'usage_reset_date': r.usage_reset_date,
            'stripe_customer_id': r.stripe_customer_id,
            'ai_count': int(ai_counts.get(r.id, 0) or 0),
            'used_ai': bool(ai_counts.get(r.id)),
            'source': source_label, 'campaign': campaign, 'method': method,
        })
    return people


def _is_paid(p):
    return (p.get('tier') or 'free') not in ('free', '')


def _current_sr_used(p, today=None):
    today = today or date.today()
    rd = p.get('usage_reset_date')
    if rd is None or rd.year != today.year or rd.month != today.month:
        return 0
    return p.get('sr_usage_month') or 0


def _hit_free_limit(p, settings, now=None):
    if _is_paid(p):
        return False
    now = now or datetime.utcnow()
    started = p.get('trial_started_at')
    expired = started is not None and now > started + timedelta(days=settings['trial_days'])
    limit = settings['free_post_trial_sr'] if expired else settings['free_trial_sr']
    return _current_sr_used(p, now.date()) >= limit


def _limit_settings():
    return {k: get_setting(k) for k in ('trial_days', 'free_trial_sr', 'free_post_trial_sr')}


def _week_start(d):
    d = d.date() if isinstance(d, datetime) else d
    return d - timedelta(days=d.weekday())


def funnel(range_days=30):
    """Full payload for GET /api/admin/growth/data. Admins excluded everywhere."""
    try:
        range_days = int(range_days)
    except (TypeError, ValueError):
        range_days = 30
    if range_days not in (7, 30, 90):
        range_days = 30
    now = datetime.utcnow()
    since = now - timedelta(days=range_days)
    people = _load_people()
    blocked = get_setting('blocked_email_domains') or []
    lim = _limit_settings()
    for p in people:
        p['class'] = classify_user(p, blocked)

    cohort = [p for p in people if p['created_at'] and p['created_at'] >= since]

    def returned(p):
        return bool(p['created_at'] and p['last_login']
                    and p['last_login'].date() > p['created_at'].date())

    steps = [
        ('Sign-ups', len(cohort)),
        ('Real (not likely bots)', sum(1 for p in cohort if p['class'] == 'real')),
        ('Used an AI tool', sum(1 for p in cohort if p['used_ai'])),
        ('Came back on another day', sum(1 for p in cohort if returned(p))),
        ('Hit the free limit', sum(1 for p in cohort if _hit_free_limit(p, lim, now))),
        ('Reached checkout', sum(1 for p in cohort if p['stripe_customer_id'])),
        ('Paid', sum(1 for p in cohort if _is_paid(p))),
    ]
    bots = {'likely_bot': 0, 'unknown': 0, 'real': 0}
    for p in cohort:
        bots[p['class']] = bots.get(p['class'], 0) + 1

    # Weekly: last 12 Monday-start weeks, zero-filled, all non-admin users.
    this_week = _week_start(now)
    weeks = [this_week - timedelta(weeks=i) for i in range(11, -1, -1)]
    wk = {w: {'week': w.isoformat(), 'signups': 0, 'real': 0, 'used_ai': 0, 'paid': 0} for w in weeks}
    for p in people:
        if not p['created_at']:
            continue
        w = _week_start(p['created_at'])
        if w in wk:
            wk[w]['signups'] += 1
            wk[w]['real'] += 1 if p['class'] == 'real' else 0
            wk[w]['used_ai'] += 1 if p['used_ai'] else 0
            wk[w]['paid'] += 1 if _is_paid(p) else 0

    src = {}
    for p in cohort:
        k = (p['source'], p['campaign'])
        e = src.setdefault(k, {'source': k[0], 'campaign': k[1], 'signups': 0,
                               'real': 0, 'used_ai': 0, 'paid': 0})
        e['signups'] += 1
        e['real'] += 1 if p['class'] == 'real' else 0
        e['used_ai'] += 1 if p['used_ai'] else 0
        e['paid'] += 1 if _is_paid(p) else 0
    sources = sorted(src.values(), key=lambda e: (-e['signups'], e['source'], e['campaign']))

    by_tier = {}
    for p in people:
        if _is_paid(p):
            by_tier[p['tier']] = by_tier.get(p['tier'], 0) + 1

    return {
        'range_days': range_days,
        'funnel': [{'step': s, 'n': n} for s, n in steps],
        'bots': bots,
        'weekly': [wk[w] for w in weeks],
        'sources': sources,
        'revenue': {'paid_users': sum(by_tier.values()), 'by_tier': by_tier,
                    'stripe_dashboard_url': STRIPE_DASHBOARD_URL},
        'links': dict(LINKS),
    }


def _person_item(p):
    def iso(d):
        return d.isoformat() if d else None
    return {
        'id': p['id'], 'name': p['full_name'] or '', 'email': p['email'] or '',
        'signed_up': iso(p['created_at']), 'last_seen': iso(p['last_login']),
        'reports_used': p['ai_count'], 'source': p['source'], 'method': p['method'],
    }


def people_lists(limit=50):
    """Three short lists of people worth writing to (admin page only; emails
    are shown to the admin, never logged).

    new_real                 real users who signed up in the last 30 days
    hit_limit_not_paid       free users at/over their current free limit
    used_once_never_returned used an AI tool but never logged in on a later day
    """
    try:
        limit = max(1, min(int(limit), 500))
    except (TypeError, ValueError):
        limit = 50
    now = datetime.utcnow()
    people = _load_people()
    blocked = get_setting('blocked_email_domains') or []
    lim = _limit_settings()
    for p in people:
        p['class'] = classify_user(p, blocked)

    def newest(lst):
        return sorted(lst, key=lambda p: p['created_at'] or datetime.min, reverse=True)[:limit]

    since = now - timedelta(days=30)
    new_real = [p for p in people if p['class'] == 'real' and p['created_at'] and p['created_at'] >= since]
    hit = [p for p in people if _hit_free_limit(p, lim, now)]
    once = [p for p in people if p['used_ai'] and not (
        p['created_at'] and p['last_login'] and p['last_login'].date() > p['created_at'].date())]
    return {
        'new_real': [_person_item(p) for p in newest(new_real)],
        'hit_limit_not_paid': [_person_item(p) for p in newest(hit)],
        'used_once_never_returned': [_person_item(p) for p in newest(once)],
    }
