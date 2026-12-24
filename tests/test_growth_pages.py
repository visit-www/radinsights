def test_public_pages_render(app):
    from flask import g
    g.pop('_login_user', None)
    c = app.test_client()
    for path in ('/', '/pricing', '/auth/register', '/auth/login', '/osce-radiology-guide', '/case-library'):
        r = c.get(path)
        assert r.status_code in (200, 302), (path, r.status_code)
        if r.status_code == 200 and path != '/auth/login':
            assert 'ri_attribution' in r.get_data(as_text=True), path
