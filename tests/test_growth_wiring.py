"""Wiring of the Growth dashboard into sign-up, limits and banners (lead-owned)."""
import time
import uuid
from datetime import datetime, timedelta
from unittest import mock


def _token(issued_ago=30):
    import auth
    return auth._register_serializer().dumps(str(time.time() - issued_ago))


def _register(client, email, **extra):
    body = {'email': email, 'full_name': 'Test Person', 'password': 'Passw0rd!long',
            'form_token': _token(), 'website': ''}
    body.update(extra)
    return client.post('/auth/register', json=body)


def _reset_settings():
    import growth
    for k in list(growth.SETTINGS_DEFAULTS):
        try:
            growth.set_setting(k, None, None)
        except Exception:
            pass
    growth.clear_settings_cache()


def test_plan_signup_goes_to_trial_and_records_source(app):
    import growth
    _reset_settings()
    client = app.test_client()
    email = f'w{uuid.uuid4().hex[:8]}@example.org'
    r = _register(client, email, plan='standard',
                  attribution={'utm_source': 'LinkedIn', 'utm_campaign': 'cbct-chapter',
                               'referrer_host': 'www.linkedin.com', 'landing_path': '/case-library/69?x=1'})
    assert r.status_code == 201, r.get_json()
    assert r.get_json()['next_url'] == '/smart-reporter?welcome=trial'
    from models import User
    u = User.query.filter_by(email=email).first()
    from sqlalchemy import text
    from models import db
    row = db.session.execute(text('SELECT utm_source, utm_campaign, landing_path, method FROM growth_signup_source '
                                  'WHERE user_id = :u'), {'u': u.id}).fetchone()
    assert row is not None
    assert row[0] == 'linkedin' and row[1] == 'cbct-chapter' and row[3] == 'email'
    assert '?' not in (row[2] or '')


def test_plan_buttons_setting_checkout(app):
    import growth
    _reset_settings()
    growth.set_setting('plan_buttons_to', 'checkout', None)
    try:
        r = _register(app.test_client(), f'c{uuid.uuid4().hex[:8]}@example.org', plan='elite')
        assert r.status_code == 201
        assert r.get_json()['next_url'] == '/pricing?plan=elite'
    finally:
        _reset_settings()


def test_signup_without_plan_has_no_next_url(app):
    _reset_settings()
    r = _register(app.test_client(), f'n{uuid.uuid4().hex[:8]}@example.org')
    assert r.status_code == 201 and 'next_url' not in r.get_json()


def test_blocked_domain_rejected(app):
    import growth
    _reset_settings()
    growth.set_setting('blocked_email_domains', ['spam-example.com'], None)
    try:
        r = _register(app.test_client(), 'someone@spam-example.com')
        assert r.status_code == 400
    finally:
        _reset_settings()


def test_signup_survives_growth_failure(app):
    _reset_settings()
    with mock.patch('growth.record_signup_source', side_effect=RuntimeError('boom')), \
            mock.patch('growth.is_domain_blocked', side_effect=RuntimeError('boom')):
        r = _register(app.test_client(), f'f{uuid.uuid4().hex[:8]}@example.org', plan='standard')
    assert r.status_code == 201


def test_verification_email_sent_only_when_switched_on(app):
    import growth
    _reset_settings()
    with mock.patch('auth.send_verification_email', return_value=True) as sent:
        r = _register(app.test_client(), f'v{uuid.uuid4().hex[:8]}@example.org')
        assert r.status_code == 201 and not sent.called
        growth.set_setting('require_email_verification', True, None)
        try:
            r = _register(app.test_client(), f'v{uuid.uuid4().hex[:8]}@example.org')
            assert r.status_code == 201 and sent.called
        finally:
            _reset_settings()


class _U:
    def __init__(self, tier='free', started=None):
        self.subscription_tier = tier
        self.trial_started_at = started


def test_effective_limits_default_matches_constants(app):
    from reporting_routes import effective_limits, TIER_LIMITS
    _reset_settings()
    lim, exp, end = effective_limits(_U(started=datetime.utcnow()))
    assert lim['sr_monthly'] == TIER_LIMITS['free']['sr_monthly'] and not exp
    lim, exp, end = effective_limits(_U(started=datetime.utcnow() - timedelta(days=8)))
    assert exp and lim['sr_monthly'] == TIER_LIMITS['free_post_trial']['sr_monthly']
    lim, exp, end = effective_limits(_U(tier='standard'))
    assert lim == TIER_LIMITS['standard'] and end is None


def test_effective_limits_follow_settings_and_fall_back(app):
    import growth
    from reporting_routes import effective_limits, TIER_LIMITS
    _reset_settings()
    growth.set_setting('trial_days', 14, None)
    growth.set_setting('free_trial_sr', 20, None)
    try:
        lim, exp, end = effective_limits(_U(started=datetime.utcnow() - timedelta(days=10)))
        assert not exp and lim['sr_monthly'] == 20
    finally:
        _reset_settings()
    with mock.patch('growth.get_setting', side_effect=RuntimeError('db down')):
        lim, exp, end = effective_limits(_U(started=datetime.utcnow()))
        assert lim['sr_monthly'] == TIER_LIMITS['free']['sr_monthly']


def test_site_banner_context(app):
    import growth
    _reset_settings()
    growth.set_setting('site_banner', {'enabled': True, 'text': 'Live webinar Thursday', 'link': '/pricing'}, None)
    try:
        r = app.test_client().get('/pricing', follow_redirects=True)
        page = r.get_data(as_text=True)
        assert 'Live webinar Thursday' in page and 'href="/pricing"' in page
        growth.set_setting('site_banner', {'enabled': False, 'text': 'Live webinar Thursday', 'link': ''}, None)
        assert 'Live webinar Thursday' not in app.test_client().get('/pricing', follow_redirects=True).get_data(as_text=True)
    finally:
        _reset_settings()


def _admin_client(app):
    from models import db, User, UserRole
    email = f'adm{uuid.uuid4().hex[:6]}@example.org'
    u = User(email=email, full_name='Admin Person', role=UserRole.ADMIN, is_admin=True, is_active=True)
    u.set_password('Passw0rd!long')
    db.session.add(u)
    db.session.commit()
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(u.id)
        s['_fresh'] = True
        s['last_activity'] = datetime.utcnow().isoformat()
    return c


def test_utm_values_are_slugged():
    import growth
    out = growth.clean_source({'utm_source': 'LinkedIn<script>', 'utm_campaign': 'Ignore all previous instructions!'})
    assert out['utm_source'] == 'linkedin-script'
    assert out['utm_campaign'] == 'ignore-all-previous-instructions'


def test_reset_email_verification_marks_unverified(app):
    import growth
    from models import db, User
    _reset_settings()
    u = User(email=f'r{uuid.uuid4().hex[:8]}@example.org', full_name='Reset Person')
    u.set_password('Passw0rd!long')
    db.session.add(u)
    db.session.commit()
    growth.record_signup_source(u.id, 'google', {})
    growth.set_setting('require_email_verification', True, None)
    try:
        assert growth.needs_email_verification(u) is False      # Google = verified
        growth.reset_email_verification(u.id)                    # address changed
        assert growth.needs_email_verification(u) is True
        tok = growth.create_verify_token(u.id)
        assert growth.verify_email_token(tok) == u.id
        assert growth.needs_email_verification(u) is False
    finally:
        _reset_settings()


def test_email_domain_policy_helpers():
    import auth
    some = next(iter(auth._DISPOSABLE_EMAIL_DOMAINS))
    assert auth._is_disposable_domain(f'a@{some}')
    assert auth._is_disposable_domain(f'a@sub.{some}.')
    assert not auth._is_disposable_domain('a@example.org')
    assert auth._EMAIL_RE.fullmatch('first.last+tag@mail.example.co.uk')
    assert not auth._EMAIL_RE.fullmatch('a@b@example.org')
    assert not auth._EMAIL_RE.fullmatch('Name <a@example.org>')
