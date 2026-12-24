"""
Admin Growth dashboard routes, attached to the existing admin_bp
(/api/admin/...). Imported at the bottom of admin_routes.py so the routes are
added before the app registers admin_bp.

CSRF: the app has no CSRF framework (no Flask-WTF/SeaSurf; admin JSON POSTs
rely on the session cookie + @require_admin). The settings POST additionally
requires a JSON body (Content-Type: application/json), which a cross-site
form cannot send without a CORS preflight, and rejects a mismatched Origin.
"""
import json
import logging
from urllib.parse import urlparse

from flask import jsonify, render_template, request
from flask_login import current_user

from access_control import require_admin
import growth

logger = logging.getLogger(__name__)


def _same_origin_ok():
    origin = request.headers.get('Origin')
    if not origin or origin == 'null':
        return True  # same-origin fetches may omit it; JSON requirement still applies
    try:
        return urlparse(origin).netloc == request.host
    except Exception:
        return False


@require_admin
def growth_page():
    return render_template('admin_growth.html',
                           settings=growth.all_settings(),
                           defaults=growth.SETTINGS_DEFAULTS,
                           schema=growth.SETTINGS_SCHEMA)


@require_admin
def growth_data():
    days = request.args.get('days', 30)
    try:
        return jsonify(growth.funnel(days))
    except Exception as e:
        logger.exception('[growth] data failed: %s', e)
        return jsonify({'error': 'Could not load growth data'}), 500


@require_admin
def growth_people():
    try:
        return jsonify(growth.people_lists(request.args.get('limit', 50)))
    except Exception as e:
        logger.exception('[growth] people failed: %s', e)
        return jsonify({'error': 'Could not load people lists'}), 500


def _settings_payload():
    return {'settings': growth.all_settings(),
            'defaults': growth.SETTINGS_DEFAULTS,
            'schema': growth.SETTINGS_SCHEMA}


@require_admin
def growth_settings_get():
    return jsonify(_settings_payload())


@require_admin
def growth_settings_post():
    if not request.is_json:
        return jsonify({'error': 'Send JSON (Content-Type: application/json)'}), 400
    if not _same_origin_ok():
        return jsonify({'error': 'Cross-origin request refused'}), 400
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get('key'), str):
        return jsonify({'error': 'Body must be {"key": ..., "value": ...}'}), 400
    key = body['key']
    if body.get('reset'):
        value = None  # reset to default
    elif 'value' in body:
        value = body['value']
    else:
        return jsonify({'error': 'Missing "value" (or send "reset": true)'}), 400
    try:
        saved = growth.set_setting(key, value, getattr(current_user, 'id', None))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        logger.exception('[growth] set_setting failed: %s', e)
        return jsonify({'error': 'Could not save the setting'}), 500
    try:
        from models import log_admin_action
        detail = json.dumps({'key': key, 'value': saved})[:1000]
        log_admin_action(current_user.id, 'growth_setting_change',
                         target_type='growth_setting', details=detail,
                         ip_address=request.remote_addr)
    except Exception:
        pass
    payload = _settings_payload()
    payload.update({'ok': True, 'key': key, 'value': saved})
    return jsonify(payload)


ROUTES = [
    ('/growth', 'growth_page', growth_page, ['GET']),
    ('/growth/data', 'growth_data', growth_data, ['GET']),
    ('/growth/people', 'growth_people', growth_people, ['GET']),
    ('/growth/settings', 'growth_settings_get', growth_settings_get, ['GET']),
    ('/growth/settings', 'growth_settings_post', growth_settings_post, ['POST']),
]


def register_routes(bp):
    for rule, endpoint, view, methods in ROUTES:
        bp.add_url_rule(rule, endpoint, view, methods=methods)


def _register_on_admin_bp():
    from admin_routes import admin_bp  # defined near the top of admin_routes.py
    if getattr(admin_bp, '_got_registered_once', False):
        logger.warning('[growth] admin_bp already registered on the app; growth routes NOT added. '
                       'Import growth_routes from admin_routes.py before the app registers admin_bp.')
        return False
    register_routes(admin_bp)
    return True


_registered = _register_on_admin_bp()
