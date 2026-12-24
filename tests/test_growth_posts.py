"""Tests for the Growth post writer (growth_posts.py). No real AI calls: call_claude
and track_ai_call are mocked."""
import json
import sys

import pytest

import growth_posts as gp


def _fake_ai(variants=3, body='Pitfall: check the second lesion. See https://evil.example/x for more.',
             hashtags=('#Radiology', 'FRCR', '#Rad Ed!')):
    payload = {'variants': [{
        'title': f'V{i}', 'body': f'{body} ({i})', 'hashtags': list(hashtags),
        'call_to_action': 'Try it', 'suggested_image_idea': 'A checklist graphic',
    } for i in range(variants)]}
    text = '```json\n' + json.dumps(payload) + '\n```'

    def _call(system_prompt, user_prompt, **kw):
        _call.calls.append({'system': system_prompt, 'user': user_prompt, 'kw': kw})
        _call.last_usage = {'input_tokens': 1200, 'output_tokens': 400}
        return text, 'claude-sonnet-4-6', 400
    _call.calls = []
    return _call


@pytest.fixture(autouse=True)
def _clean(app, monkeypatch):
    gp._reset_state()
    tracked = []
    monkeypatch.setattr(gp, 'track_ai_call', lambda **kw: tracked.append(kw) or 0.0)
    monkeypatch.setattr(gp, 'call_claude', _fake_ai())
    gp._tracked = tracked
    yield
    gp._reset_state()


def _post(client, url, payload):
    return client.post(url, data=json.dumps(payload), content_type='application/json')


# ---------------------------------------------------------------- brief

def test_routes_registered(app):
    rules = {r.rule for r in app.url_map.iter_rules()}
    for path in ('/api/admin/growth/brief', '/api/admin/growth/posts/draft',
                 '/api/admin/growth/posts', '/api/admin/growth/posts/<int:draft_id>/status',
                 '/api/admin/growth/posts/<int:draft_id>/text'):
        assert path in rules, path


def test_brief_empty_db_never_raises(app, monkeypatch):
    monkeypatch.setitem(sys.modules, 'growth', None)  # growth.py absent
    with app.test_request_context():
        brief, gen = gp.site_brief(force=True)
    assert 'PUBLIC FACTS' in brief
    assert 'Smart Reporter' in brief
    assert 'free trial' in brief.lower()
    assert 'WHAT HAS BROUGHT REAL SIGN-UPS' not in brief  # growth absent -> section skipped
    assert gen.endswith('Z')
    assert len(brief.split()) <= 2500


def test_brief_feature_paths_all_exist(app):
    with app.test_request_context():
        keys = {k for k, *_ in gp.available_features()}
    assert keys == set(gp.FEATURE_KEYS)  # a mistyped path in FEATURES fails here


def test_brief_survives_broken_parts(app, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError('db down')
    monkeypatch.setattr(gp, '_counts', boom)
    monkeypatch.setattr(gp, '_whats_new', boom)
    monkeypatch.setattr(gp, '_what_worked', boom)
    with app.test_request_context():
        brief, _ = gp.site_brief(force=True)
    assert 'RadInsights' in brief


def test_brief_includes_new_case_and_growth_sources(app, monkeypatch):
    from models import db, Case, CaseStatus, FRCRModule
    import types
    fake_growth = types.SimpleNamespace(funnel=lambda days: {'sources': [
        {'source': 'linkedin', 'campaign': 'cbct-chapter', 'signups': 4, 'real': 3, 'used_ai': 2, 'paid': 0},
        {'source': '(not recorded)', 'campaign': '', 'signups': 9, 'real': 1, 'used_ai': 0, 'paid': 0},
    ]})
    monkeypatch.setitem(sys.modules, 'growth', fake_growth)
    with app.app_context():
        c = Case(diagnosis='Growth brief test: osteoid osteoma', status=CaseStatus.PUBLISHED,
                 module=FRCRModule.MUSCULOSKELETAL_TRAUMA)
        db.session.add(c)
        db.session.commit()
        cid = c.id
    try:
        with app.test_request_context():
            brief, _ = gp.site_brief(force=True)
        assert f'/case-library/{cid}' in brief
        assert 'osteoid osteoma' in brief
        assert 'published teaching cases' in brief
        assert 'Musculoskeletal and Trauma: ' in brief
        assert 'linkedin / cbct-chapter: 4 sign-ups, 3 real' in brief
        assert '(not recorded)' not in brief
        pub, internal = brief.split('=== INTERNAL CONTEXT')
        assert 'linkedin' not in pub
    finally:
        with app.app_context():
            db.session.delete(db.session.get(Case, cid))
            db.session.commit()


def test_brief_route(admin_client):
    r = admin_client.get('/api/admin/growth/brief')
    assert r.status_code == 200
    d = r.get_json()
    assert set(d) == {'brief', 'generated_at'}
    assert 'RadInsights' in d['brief']


# ---------------------------------------------------------------- auth

def test_non_admin_forbidden(logged_in_client):
    assert logged_in_client.get('/api/admin/growth/brief').status_code == 403
    assert logged_in_client.get('/api/admin/growth/posts').status_code == 403
    r = _post(logged_in_client, '/api/admin/growth/posts/draft', {'channel': 'linkedin'})
    assert r.status_code == 403
    assert _post(logged_in_client, '/api/admin/growth/posts/1/text', {'body': 'hi'}).status_code == 403
    assert gp.call_claude.calls == []


def test_anonymous_blocked(client):
    assert client.get('/api/admin/growth/brief').status_code in (401, 302, 403)
    r = _post(client, '/api/admin/growth/posts/draft', {'channel': 'linkedin'})
    assert r.status_code in (401, 302, 403)


# ---------------------------------------------------------------- draft

@pytest.mark.parametrize('payload,msg', [
    ({'channel': 'tiktok'}, 'channel'),
    ({'channel': 'linkedin', 'goal': 'world_domination'}, 'goal'),
    ({'channel': 'linkedin', 'audience': 'aliens'}, 'audience'),
    ({'channel': 'linkedin', 'tone': 'angry'}, 'tone'),
    ({'channel': 'linkedin', 'topic': 'x' * 501}, 'topic'),
    ({'channel': 'linkedin', 'feature': 'teleport'}, 'feature'),
    ({'channel': 'linkedin', 'variants': 'lots'}, 'variants'),
    ({'channel': 'linkedin', 'link_path': '//evil.com'}, 'link_path'),
    ({'channel': 'linkedin', 'link_path': 'https://evil.com/'}, 'link_path'),
    ({'channel': 'linkedin', 'link_path': '/pricing?x=1'}, 'link_path'),
])
def test_draft_validation(admin_client, payload, msg):
    r = _post(admin_client, '/api/admin/growth/posts/draft', payload)
    assert r.status_code == 400
    assert msg in r.get_json()['error']
    assert gp.call_claude.calls == []


def test_draft_requires_json(admin_client):
    r = admin_client.post('/api/admin/growth/posts/draft', data={'channel': 'linkedin'})
    assert r.status_code == 400


def test_draft_success_caps_variants_and_appends_link(admin_client, monkeypatch):
    monkeypatch.setattr(gp, 'call_claude', _fake_ai(variants=5))
    r = _post(admin_client, '/api/admin/growth/posts/draft', {
        'channel': 'linkedin', 'goal': 'feature_launch', 'topic': 'CBCT implant chapter!',
        'feature': 'cbct', 'audience': 'dental_radiology', 'tone': 'friendly',
        'variants': 9, 'link_path': '/smart-reporter'})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert len(d['variants']) == 3 and len(d['draft_ids']) == 3
    assert all(isinstance(i, int) for i in d['draft_ids'])
    link = ('https://www.radinsights.xyz/smart-reporter?utm_source=linkedin'
            '&utm_medium=social&utm_campaign=cbct-implant-chapter')
    for v in d['variants']:
        assert v['body'].endswith(link)
        assert 'evil.example' not in v['body']  # model URLs stripped
        assert v['link'] == link and v['utm_campaign'] == 'cbct-implant-chapter'
        assert v['hashtags'] == ['#Radiology', '#FRCR', '#RadEd']
        assert '\n\n#Radiology #FRCR #RadEd\n\n' in v['body']  # paste-ready: tags then link
        assert set(v) >= {'title', 'body', 'hashtags', 'call_to_action', 'suggested_image_idea', 'draft_id'}

    call = gp.call_claude.calls[0]
    assert call['kw']['model'] == 'claude-sonnet-4-6'
    assert call['kw']['skip_preamble'] is True
    assert 'Write 3 variant(s)' in call['user']
    assert 'SITE BRIEF' in call['user'] and 'Dentoalveolar CBCT' in call['user']
    assert 'Use ONLY facts' in call['system']

    assert len(gp._tracked) == 1
    t = gp._tracked[0]
    assert t['action'] == 'growth_post_draft'
    assert t['input_tokens'] == 1200 and t['output_tokens'] == 400

    rows = admin_client.get('/api/admin/growth/posts').get_json()['drafts']
    mine = [x for x in rows if x['id'] in d['draft_ids']]
    assert len(mine) == 3
    assert all(x['status'] == 'draft' and x['channel'] == 'linkedin'
               and x['utm_campaign'] == 'cbct-implant-chapter' and x['posted_url'] is None for x in mine)


def test_draft_defaults_campaign_to_goal_and_root_path(admin_client):
    r = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'whatsapp', 'goal': 'sign_ups'})
    assert r.status_code == 200
    v = r.get_json()['variants'][0]
    assert v['body'].endswith('https://www.radinsights.xyz/?utm_source=whatsapp&utm_medium=social&utm_campaign=sign-ups')
    assert v['hashtags'] == []  # no hashtags on WhatsApp
    assert len(r.get_json()['variants']) == 1  # default 1 variant


def test_draft_ai_failure_is_502(admin_client, monkeypatch):
    def fail(*a, **k):
        raise RuntimeError('API error (HTTP 529)')
    monkeypatch.setattr(gp, 'call_claude', fail)
    r = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'x'})
    assert r.status_code == 502
    assert 'try again' in r.get_json()['error'].lower()
    assert gp._tracked and gp._tracked[0]['status'] == 'error'
    assert gp._tracked[0]['input_tokens'] == 0 and gp._tracked[0]['output_tokens'] == 0


def test_draft_bad_json_is_502(admin_client, monkeypatch):
    monkeypatch.setattr(gp, 'call_claude', lambda *a, **k: ('Sure! Here are some posts.', 'm', 5))
    r = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'x'})
    assert r.status_code == 502


def test_draft_rate_limit(admin_client, monkeypatch):
    monkeypatch.setattr(gp, 'RATE_LIMIT_PER_HOUR', 2)
    for _ in range(2):
        assert _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'x'}).status_code == 200
    r = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'x'})
    assert r.status_code == 429
    assert len(gp.call_claude.calls) == 2


# ---------------------------------------------------------------- status

def test_status_update(admin_client):
    d = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'linkedin'}).get_json()
    did = d['draft_ids'][0]
    url = f'/api/admin/growth/posts/{did}/status'

    assert _post(admin_client, url, {'status': 'published'}).status_code == 400
    assert _post(admin_client, url, {'status': 'posted', 'posted_url': 'javascript:alert(1)'}).status_code == 400
    assert _post(admin_client, '/api/admin/growth/posts/999999/status', {'status': 'posted'}).status_code == 404

    r = _post(admin_client, url, {'status': 'posted', 'posted_url': 'https://www.linkedin.com/posts/abc'})
    assert r.status_code == 200
    row = r.get_json()['draft']
    assert row['status'] == 'posted' and row['posted_url'] == 'https://www.linkedin.com/posts/abc'

    r = _post(admin_client, url, {'status': 'discarded'})
    assert r.get_json()['draft']['status'] == 'discarded'
    assert r.get_json()['draft']['posted_url'] == 'https://www.linkedin.com/posts/abc'


def test_text_update(admin_client):
    d = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'linkedin'}).get_json()
    did = d['draft_ids'][0]
    url = f'/api/admin/growth/posts/{did}/text'

    assert _post(admin_client, url, {'body': '   '}).status_code == 400
    assert _post(admin_client, url, {'body': 123}).status_code == 400
    assert _post(admin_client, url, {'body': 'x' * 8000}).status_code == 400
    assert _post(admin_client, '/api/admin/growth/posts/999999/text', {'body': 'hi'}).status_code == 404
    assert admin_client.post(url, data={'body': 'hi'}).status_code == 400  # JSON only

    r = _post(admin_client, url, {'body': '  Edited post\n\n#Radiology  '})
    assert r.status_code == 200
    assert r.get_json()['draft']['body'] == 'Edited post\n\n#Radiology'
    rows = admin_client.get('/api/admin/growth/posts').get_json()['drafts']
    assert next(x for x in rows if x['id'] == did)['body'] == 'Edited post\n\n#Radiology'

    # Status changes keep the edited text; a draft can go back to draft.
    sr = _post(admin_client, f'/api/admin/growth/posts/{did}/status', {'status': 'draft'})
    assert sr.get_json()['draft']['body'] == 'Edited post\n\n#Radiology'


def test_list_shape_and_limit(admin_client):
    r = admin_client.get('/api/admin/growth/posts')
    assert r.status_code == 200
    d = r.get_json()
    assert isinstance(d['drafts'], list) and len(d['drafts']) <= 50


def test_helpers():
    assert gp.slugify('CBCT: Implant  chapter!!') == 'cbct-implant-chapter'
    assert gp.slugify('') == 'post'
    assert len(gp.slugify('a' * 200)) <= 60
    assert gp.tracked_link('x', 'c', '/pricing') == \
        'https://www.radinsights.xyz/pricing?utm_source=x&utm_medium=social&utm_campaign=c'


def test_x_post_kept_within_280(admin_client, monkeypatch):
    long_body = ' '.join(['Remember the ring-enhancing lesion differential'] * 20)
    monkeypatch.setattr(gp, 'call_claude', _fake_ai(variants=1, body=long_body))
    r = _post(admin_client, '/api/admin/growth/posts/draft', {'channel': 'x', 'topic': 'ring lesions'})
    assert r.status_code == 200
    v = r.get_json()['variants'][0]
    text_part, link = v['body'].rsplit('\n\n', 1)
    assert link == v['link']
    assert len(text_part) + 2 + gp.X_LINK_CHARS <= 280
    assert text_part.endswith('#Radiology #FRCR')  # max 2 tags on X
    assert '...' in text_part
