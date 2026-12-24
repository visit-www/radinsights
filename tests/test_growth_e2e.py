"""End-to-end Growth dashboard check in the real app (AI mocked)."""
from unittest import mock


def _reset_settings():
    import growth
    for k in list(growth.SETTINGS_DEFAULTS):
        try:
            growth.set_setting(k, None, None)
        except Exception:
            pass
    growth.clear_settings_cache()


def test_dashboard_end_to_end_with_mocked_ai(app, admin_client):
    import json as _json
    c = admin_client
    page = c.get('/api/admin/growth')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'Post writer' in html and 'Where users come from' in html
    assert c.get('/api/admin/growth/settings').status_code == 200
    r = c.post('/api/admin/growth/settings', json={'key': 'trial_days', 'value': 10})
    assert r.status_code == 200 and r.get_json()['value'] == 10
    assert c.post('/api/admin/growth/settings', json={'key': 'trial_days', 'value': 999}).status_code == 400
    assert c.post('/api/admin/growth/settings', json={'key': 'trial_days', 'reset': True}).status_code == 200
    d = c.get('/api/admin/growth/data?days=7').get_json()
    assert {'funnel', 'bots', 'weekly', 'sources', 'links'} <= set(d)
    p = c.get('/api/admin/growth/people').get_json()
    assert {'new_real', 'hit_limit_not_paid', 'used_once_never_returned'} <= set(p)
    assert 'brief' in c.get('/api/admin/growth/brief').get_json()
    fake = _json.dumps({'variants': [{'title': 't', 'body': 'A useful CBCT pitfall.', 'hashtags': ['#Radiology'],
                                      'call_to_action': 'Read it', 'suggested_image_idea': 'diagram'}]})
    with mock.patch('growth_posts.call_claude', return_value=(fake, 'claude-sonnet-4-6', 100)), mock.patch('growth_posts.track_ai_call'):
        r = c.post('/api/admin/growth/posts/draft', json={'channel': 'linkedin', 'goal': 'teaching_value',
                                                          'topic': 'CBCT implant chapter', 'variants': 1,
                                                          'link_path': '/case-library/69'})
    assert r.status_code == 200, r.get_json()
    v = r.get_json()['variants'][0]
    assert 'utm_source=linkedin' in v['body'] and '/case-library/69' in v['body']
    did = r.get_json()['draft_ids'][0]
    r = c.post(f'/api/admin/growth/posts/{did}/status', json={'status': 'posted',
                                                               'posted_url': 'https://www.linkedin.com/feed/'})
    assert r.status_code == 200
    log = c.get('/api/admin/growth/posts').get_json()['drafts']
    assert any(x['id'] == did and x['status'] == 'posted' for x in log)
    _reset_settings()
