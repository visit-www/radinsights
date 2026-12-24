"""Tests for growth.py (settings, attribution, verification, classification,
funnel, people lists) and growth_routes.py (admin JSON endpoints)."""
import uuid
from datetime import datetime, timedelta, date

import pytest
from sqlalchemy import text


@pytest.fixture
def g(app):
    """growth module with clean tables and a cleared cache."""
    import growth
    with app.app_context():
        from models import db
        growth._reset_tables_state()
        growth.clear_settings_cache()
        assert growth.ensure_growth_tables()
        with db.engine.begin() as conn:
            conn.execute(text('DELETE FROM growth_setting'))
            conn.execute(text('DELETE FROM growth_signup_source'))
        growth.clear_settings_cache()
        yield growth
        db.session.rollback()
        growth._reset_tables_state()
        growth.ensure_growth_tables()
        with db.engine.begin() as conn:
            conn.execute(text('DELETE FROM growth_setting'))
            conn.execute(text('DELETE FROM growth_signup_source'))
        growth.clear_settings_cache()


@pytest.fixture
def make_user(app):
    """Factory for seeded users; deletes them (and their AI log rows) afterwards."""
    from models import db, User, UserRole, AIAuditLog
    created = []

    def _make(email=None, name='Jane Doe', created_at=None, last_login=None,
              tier='free', admin=False, ai=0, stripe=None, sr=0, reset=None,
              trial_started_at=None, google_id=None):
        email = email or f'u{uuid.uuid4().hex[:10]}@example.org'
        u = User(email=email, full_name=name, password_hash='x',
                 role=UserRole.ADMIN if admin else UserRole.STUDENT,
                 is_admin=admin, is_active=True,
                 created_at=created_at or datetime.utcnow(), last_login=last_login,
                 subscription_tier=tier, stripe_customer_id=stripe,
                 sr_usage_month=sr, usage_reset_date=reset,
                 trial_started_at=trial_started_at, google_id=google_id)
        db.session.add(u)
        db.session.commit()
        for _ in range(ai):
            db.session.add(AIAuditLog(user_id=u.id, action='test_action'))
        db.session.commit()
        created.append(u.id)
        return u

    yield _make
    db.session.rollback()
    for uid in created:
        AIAuditLog.query.filter_by(user_id=uid).delete()
        u = db.session.get(User, uid)
        if u:
            db.session.delete(u)
    db.session.commit()


# ---------------------------------------------------------------- settings

def test_settings_defaults(g):
    for k, v in g.SETTINGS_DEFAULTS.items():
        assert g.get_setting(k) == v
    assert g.get_setting('trial_days') == 7
    assert g.get_setting('plan_buttons_to') == 'trial'
    assert set(g.SETTINGS_SCHEMA) == set(g.SETTINGS_DEFAULTS)


def test_get_setting_returns_copy(g):
    v = g.get_setting('blocked_email_domains')
    v.append('evil.com')
    assert g.get_setting('blocked_email_domains') == []


def test_set_setting_roundtrip_and_cache_clear(g):
    assert g.get_setting('trial_days') == 7  # warms cache
    assert g.set_setting('trial_days', 14, 1) == 14
    assert g.get_setting('trial_days') == 14  # cache cleared by set
    assert g.set_setting('trial_days', '21', 1) == 21  # numeric string accepted
    assert g.set_setting('trial_days', None, 1) == 7   # reset
    assert g.get_setting('trial_days') == 7


@pytest.mark.parametrize('key,value', [
    ('trial_days', 0), ('trial_days', 61), ('trial_days', True), ('trial_days', 2.5),
    ('trial_days', 'abc'), ('free_trial_sr', 201), ('free_post_trial_radiq', -1),
    ('plan_buttons_to', 'stripe'), ('require_email_verification', 'maybe'),
    ('blocked_email_domains', ['not a domain']), ('blocked_email_domains', 5),
    ('site_banner', 'hi'), ('site_banner', {'enabled': True, 'text': ''}),
    ('site_banner', {'enabled': True, 'text': 'x', 'link': 'javascript:alert(1)'}),
    ('site_banner', {'enabled': True, 'text': 'x', 'link': '//evil.com'}),
    ('welcome_banner_text', 'x' * 501), ('no_such_key', 1),
])
def test_set_setting_rejects_invalid(g, key, value):
    with pytest.raises(ValueError):
        g.set_setting(key, value, 1)


def test_set_setting_normalises(g):
    assert g.set_setting('blocked_email_domains', '@Spam.com\nspam.com, other.io', 1) == ['spam.com', 'other.io']
    assert g.set_setting('require_email_verification', 'true', 1) is True
    b = g.set_setting('site_banner', {'enabled': True, 'text': ' Hello ', 'link': '/pricing'}, 1)
    assert b == {'enabled': True, 'text': 'Hello', 'link': '/pricing'}


def test_cache_holds_for_ttl(g, app):
    from models import db
    assert g.get_setting('trial_days') == 7
    with db.engine.begin() as conn:  # write behind the cache's back
        conn.execute(text("INSERT INTO growth_setting (key, value) VALUES ('trial_days', '30')"))
    assert g.get_setting('trial_days') == 7  # still cached
    g.clear_settings_cache()
    assert g.get_setting('trial_days') == 30


def test_corrupt_stored_value_falls_back(g, app):
    from models import db
    with db.engine.begin() as conn:
        conn.execute(text("INSERT INTO growth_setting (key, value) VALUES ('trial_days', '999')"))
        conn.execute(text("INSERT INTO growth_setting (key, value) VALUES ('free_trial_sr', 'not json')"))
    g.clear_settings_cache()
    assert g.get_setting('trial_days') == 7
    assert g.get_setting('free_trial_sr') == 10


def test_get_setting_falls_back_on_broken_table_and_keeps_caller_work(g, app, make_user):
    """A broken growth table returns defaults and never discards the caller's pending work."""
    from models import db, User
    u = make_user()
    u.full_name = 'Pending Change'  # pending, uncommitted change in the caller's session
    with db.engine.begin() as conn:
        conn.execute(text('DROP TABLE growth_setting'))
    g._reset_tables_state()
    g.clear_settings_cache()
    g._tables_state['next_try'] = 1e18  # block re-creation so the read really fails
    try:
        assert g.get_setting('trial_days') == 7
        assert g.get_setting('blocked_email_domains') == []
        assert g.is_domain_blocked('a@b.com') is False
        assert u in db.session.dirty  # caller's change survived
        db.session.commit()
        db.session.expire_all()
        assert db.session.get(User, u.id).full_name == 'Pending Change'
    finally:
        g._reset_tables_state()
        g.ensure_growth_tables()


def test_set_setting_raises_when_storage_unavailable(g, monkeypatch):
    monkeypatch.setattr(g, 'ensure_growth_tables', lambda: False)
    with pytest.raises(RuntimeError):
        g.set_setting('trial_days', 10, 1)


# ---------------------------------------------------------------- attribution

def test_clean_source(g):
    out = g.clean_source({
        'utm_source': '  LinkedIn ', 'utm_medium': 'Social', 'utm_campaign': 'CBCT-Chapter' + 'x' * 300,
        'referrer': 'https://www.LinkedIn.com/feed/?trk=abc&email=a@b.com',
        'landing_path': '/case-library/69?utm_source=linkedin&token=secret#frag',
        'evil': 'drop me', 'email': 'a@b.com',
    })
    assert set(out) == {'utm_source', 'utm_medium', 'utm_campaign', 'referrer_host', 'landing_path'}
    assert out['utm_source'] == 'linkedin'
    assert out['utm_medium'] == 'social'
    assert out['utm_campaign'].startswith('cbct-chapter') and len(out['utm_campaign']) == 150
    assert out['referrer_host'] == 'www.linkedin.com'
    assert out['landing_path'] == '/case-library/69'


def test_clean_source_edge_cases(g):
    assert g.clean_source(None) == {}
    assert g.clean_source('nope') == {}
    assert g.clean_source({'utm_source': 123, 'referrer': None}) == {}
    assert g.clean_source({'referrer': 'google.com/search?q=x'})['referrer_host'] == 'google.com'
    assert g.clean_source({'referrer_host': 'bing.com:443'})['referrer_host'] == 'bing.com'
    assert g.clean_source({'landing_path': 'https://www.radinsights.xyz/pricing?x=1'})['landing_path'] == '/pricing'
    assert len(g.clean_source({'landing_path': '/' + 'a' * 600})['landing_path']) == 255
    assert g.clean_source({'utm_source': 'a\x00b\nc'})['utm_source'] == 'abc'


def _source_row(app, uid):
    from models import db
    with db.engine.connect() as conn:
        return conn.execute(text('SELECT * FROM growth_signup_source WHERE user_id = :u'),
                            {'u': uid}).mappings().first()


def test_record_signup_source_first_touch(g, app, make_user):
    u = make_user()
    g.record_signup_source(u.id, 'email', {'utm_source': 'LinkedIn', 'utm_campaign': 'c1',
                                           'referrer': 'https://t.co/x?y'})
    row = _source_row(app, u.id)
    assert row['utm_source'] == 'linkedin' and row['utm_campaign'] == 'c1'
    assert row['referrer_host'] == 't.co' and row['method'] == 'email'
    assert row['email_verified_at'] is None
    g.record_signup_source(u.id, 'google', {'utm_source': 'other'})  # first touch kept
    assert _source_row(app, u.id)['utm_source'] == 'linkedin'


def test_record_signup_source_google_is_verified(g, app, make_user):
    u = make_user()
    g.record_signup_source(u.id, 'google', {})
    row = _source_row(app, u.id)
    assert row['method'] == 'google' and row['email_verified_at'] is not None


def test_record_signup_source_never_raises(g, app, make_user, monkeypatch):
    from models import db, User
    assert g.record_signup_source(None, 'email', {}) is None
    assert g.record_signup_source(1, 'email', 'garbage') is None
    u = make_user()
    # no table at all, and ensure_growth_tables lying that it exists
    with db.engine.begin() as conn:
        conn.execute(text('DROP TABLE growth_signup_source'))
    monkeypatch.setattr(g, 'ensure_growth_tables', lambda: True)
    u.full_name = 'Still Here'
    assert g.record_signup_source(u.id, 'email', {'utm_source': 'x'}) is None
    assert g.create_verify_token(u.id) is None
    assert g.verify_email_token('a' * 43) is None
    assert g.needs_email_verification(u) is False
    db.session.commit()  # caller's session still usable
    db.session.expire_all()
    assert db.session.get(User, u.id).full_name == 'Still Here'
    monkeypatch.undo()
    g._reset_tables_state()
    assert g.ensure_growth_tables()


def test_is_domain_blocked(g):
    assert g.is_domain_blocked('a@spam.com') is False
    g.set_setting('blocked_email_domains', ['spam.com'], 1)
    assert g.is_domain_blocked('a@spam.com') is True
    assert g.is_domain_blocked('A@SPAM.COM') is True
    assert g.is_domain_blocked('a@mail.spam.com') is True
    assert g.is_domain_blocked('a@notspam.com') is False
    assert g.is_domain_blocked('not-an-email') is False
    assert g.is_domain_blocked(None) is False


def test_is_domain_blocked_never_raises(g, monkeypatch):
    def boom(_k):
        raise RuntimeError('db down')
    monkeypatch.setattr(g, 'get_setting', boom)
    assert g.is_domain_blocked('a@spam.com') is False


# ---------------------------------------------------------------- verification

def test_needs_email_verification_truth_table(g, app, make_user):
    email_user, google_user, no_row = make_user(), make_user(), make_user()
    g.record_signup_source(email_user.id, 'email', {})
    g.record_signup_source(google_user.id, 'google', {})

    # setting off -> never
    for u in (email_user, google_user, no_row):
        assert g.needs_email_verification(u) is False

    g.set_setting('require_email_verification', True, 1)
    assert g.needs_email_verification(email_user) is True
    assert g.needs_email_verification(google_user) is False
    assert g.needs_email_verification(no_row) is False
    assert g.needs_email_verification(None) is False

    tok = g.create_verify_token(email_user.id)
    assert g.verify_email_token(tok) == email_user.id
    assert g.needs_email_verification(email_user) is False


def test_token_create_verify(g, app, make_user):
    u = make_user()
    tok = g.create_verify_token(u.id)  # creates an 'email' row if missing
    assert isinstance(tok, str) and 20 <= len(tok) <= 64
    row = _source_row(app, u.id)
    assert row['method'] == 'email' and row['verify_token'] == tok
    tok2 = g.create_verify_token(u.id)  # replaces the old token
    assert tok2 != tok
    assert g.verify_email_token(tok) is None
    assert g.verify_email_token(tok2) == u.id
    row = _source_row(app, u.id)
    assert row['verify_token'] is None and row['email_verified_at'] is not None
    assert g.verify_email_token(tok2) is None  # single use
    for bad in (None, '', 'short', 'x' * 65, "'; DROP TABLE x; --", 123):
        assert g.verify_email_token(bad) is None
    assert g.create_verify_token(None) is None


# ---------------------------------------------------------------- classification

def _row(**kw):
    base = {'email': 'jane@example.org', 'full_name': 'Jane Doe',
            'created_at': datetime(2026, 12, 1, 10, 0), 'last_login': None, 'used_ai': False}
    base.update(kw)
    return base


def test_classify_user(g):
    c = lambda **kw: g.classify_user(_row(**kw), blocked_domains=['spam.io'])
    # real
    assert c(used_ai=True) == 'real'
    assert c(email='abc12345@x.com', used_ai=True) == 'real'
    assert c(last_login=datetime(2026, 12, 2, 9, 0)) == 'real'
    # likely bot: never returned + no AI + a bot signal
    assert c(email='abcd12345@gmail.com') == 'likely_bot'
    assert c(email='abc1234@gmail.com', last_login=datetime(2026, 12, 1, 10, 5)) == 'likely_bot'
    assert c(email='jane@spam.io') == 'likely_bot'
    assert c(email='jane@mail.spam.io') == 'likely_bot'
    assert c(full_name='12345') == 'likely_bot'
    assert c(full_name=None) == 'likely_bot'
    # unknown
    assert c() == 'unknown'                                         # no signal
    assert c(email='abc123@gmail.com') == 'unknown'                 # only 3 digits
    assert c(email='a1b2c3d4@gmail.com') == 'unknown'               # not letters-then-digits
    assert c(email='abcd12345@gmail.com',
             last_login=datetime(2026, 12, 1, 14, 0)) == 'unknown'  # returned same day, >10 min
    assert g.classify_user(None) in ('unknown', 'likely_bot')
    assert g.classify_user({'created_at': 'garbage', 'last_login': 'x'}) == 'unknown'


def test_classify_user_accepts_objects(g):
    class R:
        email = 'zz99999@x.com'; full_name = 'Z'; used_ai = False
        created_at = datetime(2026, 12, 1); last_login = None
    assert g.classify_user(R(), blocked_domains=[]) == 'likely_bot'


# ---------------------------------------------------------------- funnel / people

def _steps(f):
    return {s['step']: s['n'] for s in f['funnel']}


def test_funnel_and_people(g, app, make_user):
    now = datetime.utcnow()
    today = date.today()
    base = g.funnel(30)
    base_people = g.people_lists()

    real_ai = make_user(name='Real AI', created_at=now - timedelta(days=3),
                        last_login=now - timedelta(days=1), ai=2, stripe='cus_test_1',
                        sr=10, reset=today, trial_started_at=now - timedelta(days=3))
    g.record_signup_source(real_ai.id, 'email', {'utm_source': 'linkedin', 'utm_campaign': 'cbct'})
    bot = make_user(email=f'qwerty{uuid.uuid4().int % 10**8:08d}@example.org',
                    created_at=now - timedelta(days=2))
    paid = make_user(name='Paid Person', created_at=now - timedelta(days=5),
                     last_login=now - timedelta(days=2), tier='standard', stripe='cus_test_2', ai=1)
    once = make_user(name='Once Only', created_at=now - timedelta(days=4),
                     last_login=now - timedelta(days=4) + timedelta(minutes=1), ai=1,
                     sr=3, reset=today, trial_started_at=now - timedelta(days=20))  # post-trial limit 2
    old = make_user(name='Old User', created_at=now - timedelta(days=60))
    admin = make_user(name='Admin', admin=True, created_at=now - timedelta(days=1), ai=3,
                      stripe='cus_admin', tier='elite')

    f = g.funnel(30)
    s, b = _steps(f), _steps(base)
    d = {k: s[k] - b[k] for k in s}
    assert [x['step'] for x in f['funnel']] == [
        'Sign-ups', 'Real (not likely bots)', 'Used an AI tool', 'Came back on another day',
        'Hit the free limit', 'Reached checkout', 'Paid']
    assert d == {'Sign-ups': 4, 'Real (not likely bots)': 3, 'Used an AI tool': 3,
                 'Came back on another day': 2, 'Hit the free limit': 2,
                 'Reached checkout': 2, 'Paid': 1}
    assert f['bots']['likely_bot'] - base['bots']['likely_bot'] == 1
    assert f['bots']['real'] - base['bots']['real'] == 3
    assert f['range_days'] == 30
    assert len(f['weekly']) == 12
    assert all(set(w) == {'week', 'signups', 'real', 'used_ai', 'paid'} for w in f['weekly'])
    assert date.fromisoformat(f['weekly'][-1]['week']).weekday() == 0
    assert sum(w['signups'] for w in f['weekly']) - sum(w['signups'] for w in base['weekly']) == 5  # incl. 60-day-old user
    li = [x for x in f['sources'] if x['source'] == 'linkedin' and x['campaign'] == 'cbct']
    assert li and li[0]['signups'] == 1 and li[0]['real'] == 1 and li[0]['used_ai'] == 1
    assert any(x['source'] == '(not recorded)' for x in f['sources'])
    assert f['revenue']['paid_users'] - base['revenue']['paid_users'] == 1
    assert f['revenue']['by_tier'].get('standard', 0) - base['revenue']['by_tier'].get('standard', 0) == 1
    assert 'elite' not in f['revenue']['by_tier'] or \
        f['revenue']['by_tier']['elite'] == base['revenue']['by_tier'].get('elite', 0)
    assert set(f['links']) == {'vercel_analytics', 'stripe_promos', 'search_console'}

    # 90-day range picks up the old user; bad range -> 30
    assert _steps(g.funnel(90))['Sign-ups'] - _steps(base)['Sign-ups'] >= 5
    assert g.funnel('bogus')['range_days'] == 30
    assert g.funnel(45)['range_days'] == 30

    p = g.people_lists()
    ids = lambda lst: {x['id'] for x in lst}
    assert real_ai.id in ids(p['new_real']) and paid.id in ids(p['new_real'])
    assert bot.id not in ids(p['new_real']) and old.id not in ids(p['new_real'])
    assert real_ai.id in ids(p['hit_limit_not_paid']) and once.id in ids(p['hit_limit_not_paid'])
    assert paid.id not in ids(p['hit_limit_not_paid'])
    assert once.id in ids(p['used_once_never_returned'])
    assert real_ai.id not in ids(p['used_once_never_returned'])
    for lst in p.values():
        assert admin.id not in ids(lst)
    item = next(x for x in p['new_real'] if x['id'] == real_ai.id)
    assert set(item) == {'id', 'name', 'email', 'signed_up', 'last_seen', 'reports_used', 'source', 'method'}
    assert item['reports_used'] == 2 and item['source'] == 'linkedin' and item['method'] == 'email'
    assert item['email'] == real_ai.email
    assert len(g.people_lists(limit=1)['new_real']) <= 1
    del base_people


def test_hit_limit_uses_settings_and_current_month(g, app, make_user):
    now = datetime.utcnow()
    last_month = (date.today().replace(day=1) - timedelta(days=1))
    stale = make_user(created_at=now - timedelta(days=1), sr=50, reset=last_month,
                      trial_started_at=now - timedelta(days=1))
    fresh = make_user(created_at=now - timedelta(days=1), sr=5, reset=date.today(),
                      trial_started_at=now - timedelta(days=1))
    ids = lambda: {x['id'] for x in g.people_lists(limit=500)['hit_limit_not_paid']}
    assert stale.id not in ids()       # last month's counter does not count
    assert fresh.id not in ids()       # 5 < 10 trial limit
    g.set_setting('free_trial_sr', 5, 1)
    assert fresh.id in ids()


# ---------------------------------------------------------------- routes

def _routes_registered(app):
    return any(r.rule == '/api/admin/growth/data' for r in app.url_map.iter_rules())


def test_routes_require_admin(app, client, logged_in_client):
    if not _routes_registered(app):
        pytest.skip('growth_routes not imported by admin_routes.py yet')
    assert client.get('/api/admin/growth/data').status_code in (401, 403, 302)
    assert logged_in_client.get('/api/admin/growth/data').status_code in (401, 403, 302)
    assert logged_in_client.post('/api/admin/growth/settings',
                                 json={'key': 'trial_days', 'value': 9}).status_code in (401, 403, 302)


def test_routes_admin_json(app, g, admin_client):
    if not _routes_registered(app):
        pytest.skip('growth_routes not imported by admin_routes.py yet')
    r = admin_client.get('/api/admin/growth/data?days=7')
    assert r.status_code == 200
    j = r.get_json()
    assert j['range_days'] == 7 and len(j['funnel']) == 7 and len(j['weekly']) == 12
    r = admin_client.get('/api/admin/growth/people')
    assert r.status_code == 200
    assert set(r.get_json()) == {'new_real', 'hit_limit_not_paid', 'used_once_never_returned'}
    r = admin_client.get('/api/admin/growth/settings')
    assert r.status_code == 200 and set(r.get_json()) == {'settings', 'defaults', 'schema'}

    r = admin_client.post('/api/admin/growth/settings', json={'key': 'trial_days', 'value': 14})
    assert r.status_code == 200
    assert r.get_json()['settings']['trial_days'] == 14 and r.get_json()['value'] == 14
    r = admin_client.post('/api/admin/growth/settings', json={'key': 'trial_days', 'value': 999})
    assert r.status_code == 400 and 'between' in r.get_json()['error']
    r = admin_client.post('/api/admin/growth/settings', json={'key': 'trial_days', 'reset': True})
    assert r.status_code == 200 and r.get_json()['settings']['trial_days'] == 7
    r = admin_client.post('/api/admin/growth/settings', json={'key': 'trial_days'})
    assert r.status_code == 400
    # non-JSON body (cross-site form) refused
    r = admin_client.post('/api/admin/growth/settings', data={'key': 'trial_days', 'value': '9'})
    assert r.status_code == 400
    # cross-origin refused
    r = admin_client.post('/api/admin/growth/settings', json={'key': 'trial_days', 'value': 9},
                          headers={'Origin': 'https://evil.example'})
    assert r.status_code == 400
    assert g.get_setting('trial_days') == 7
