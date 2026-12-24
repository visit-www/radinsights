"""
User authentication module
Handles login, signup, password recovery, and session management
"""
from flask import Blueprint, render_template, request, jsonify, redirect, url_for, session, current_app
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from models import db, User, UserRole
from datetime import datetime, timedelta
import os
import secrets
import logging
import requests as http_requests
import cloudinary
import cloudinary.uploader

logger = logging.getLogger(__name__)

auth_bp = Blueprint('auth', __name__, url_prefix='/auth')

# Account recovery period (days after soft delete during which account can be recovered)
RECOVERY_PERIOD_DAYS = 31  # 30 days + 1 day grace period

# Login rate limiting (brute force protection)
MAX_FAILED_LOGINS = 5
LOCKOUT_MINUTES = 15

# Shared email signature appended to all outgoing emails
EMAIL_SIGNATURE = """
<table style="font-family:Arial, sans-serif; font-size:13px; color:rgb(31, 41, 55); line-height:1.5; margin-top:24px;">
    <tbody>
        <tr>
            <td style="padding-right:10px; vertical-align:middle">
                <img src="https://res.cloudinary.com/dx7b7chvn/image/upload/q_auto,w_200/v1769503548/frcr-rev-logo-transp_o2hmrq.png" width="110" style="display:block">
            </td>
            <td style="vertical-align:middle">
                <div style="font-size:16px; font-weight:700; color:rgb(17, 24, 39)">
                    <span style="color:rgb(255, 127, 0)">RadInsights</span>
                </div>
                <div style="color:rgb(55, 65, 81); margin-top:2px">
                    <b>Smart Reporting</b> - RadInsights Intelligence.
                </div>
                <div><hr style="border:none; border-top:1px solid #e5e7eb; margin:4px 0;">
                    <b>RadIQ</b> - Smart radiology department workflow.
                </div>
                <div><hr style="border:none; border-top:1px solid #e5e7eb; margin:4px 0;">
                    <b>Radiology learning</b> - Learn as you report.
                </div>
                <div><hr style="border:none; border-top:1px solid #e5e7eb; margin:4px 0;">
                    <b>Exam preparation</b> - Practice intelligently.
                </div>
                <div><hr style="border:none; border-top:1px solid #e5e7eb; margin:4px 0;">
                    <a href="https://www.radinsights.xyz" style="text-decoration:none; color:rgb(37, 99, 235); font-weight:500" target="_blank">www.radinsights.xyz</a>
                </div>
                <div style="margin-top:6px; font-size:12px; color:rgb(107, 114, 128); font-style:italic; font-family:Georgia, 'Times New Roman', serif;">
                    Built for radiologists by radiologists, manifestation of a radiologist's
                    <span style="color:rgb(255, 127, 0); font-weight:600">Ikigai</span>
                </div>
            </td>
        </tr>
    </tbody>
</table>
"""

def send_recovery_email(email, token):
    """
    Send password recovery email using Resend SDK
    Free tier: 100 emails/day, 3000/month
    """
    import resend
    
    # Build recovery URL properly
    app_url = os.getenv('APP_URL', 'https://www.radinsights.xyz').rstrip('/')
    reset_path = url_for('auth.reset_password', token=token, _external=False)
    recovery_url = f"{app_url}{reset_path}"
    logger.info(f"Recovery URL generated: {recovery_url}")
    
    # Get API key from environment
    resend_key = os.getenv('RESEND_API_KEY')
    
    if not resend_key:
        logger.warning("RESEND_API_KEY not configured - cannot send recovery email")
        return False
    
    resend.api_key = resend_key
    
    # Use verified domain or Resend's test domain
    from_email = os.getenv('EMAIL_FROM', "RadInsights <contact@radinsights.xyz>")
    
    try:
        params = {
            "from": from_email,
            "to": [email],
            "subject": "Reset Your RadInsights Password",
            "html": f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                <h2 style="color: #2c3e50;">Password Reset Request</h2>
                <p>We received a request to reset your password for RadInsights.</p>
                <p style="margin: 30px 0;">
                    <a href="{recovery_url}" style="background-color: #e96304; color: white; padding: 12px 24px; text-decoration: none; border-radius: 5px; display: inline-block;">
                        Reset Password
                    </a>
                </p>
                <p style="color: #666;">If you didn't request this, you can safely ignore this email.</p>
                <p style="color: #999; font-size: 12px;">This link expires in 24 hours.</p>
                {EMAIL_SIGNATURE}
            </div>
            """
        }
        
        response = resend.Emails.send(params)
        logger.info(f"Recovery email sent to {email}: {response}")
        return True

    except Exception as e:
        logger.error(f"Failed to send recovery email to {email}: {e}")
        return False


def send_admin_approval_email(requesting_admin_email, requesting_admin_name, target_user_email, 
                               target_user_name, action, code, action_details=None):
    """
    Send approval code email to superadmin when a non-superadmin admin tries to perform
    a restricted action (promote to admin, delete admin, etc.)
    
    Args:
        requesting_admin_email: Email of the admin requesting the action
        requesting_admin_name: Name of the admin requesting the action
        target_user_email: Email of the user being affected
        target_user_name: Name of the user being affected
        action: Description of the action (e.g., "promote to Admin", "delete user")
        code: The 8-character approval code
        action_details: Dict with additional details (old_role, new_role, etc.)
    
    Returns:
        dict: {'success': bool, 'error': str or None, 'email_id': str or None}
    """
    import resend
    from datetime import datetime
    
    # Superadmin email - configurable via env for testing with Resend free tier
    # In production with verified domain, this should always be the real superadmin
    SUPERADMIN_EMAIL = os.getenv('SUPERADMIN_EMAIL')
    if not SUPERADMIN_EMAIL:
        logger.warning("SUPERADMIN_EMAIL not set — admin notifications disabled")
        return
    
    resend_key = os.getenv('RESEND_API_KEY')
    
    if not resend_key:
        error_msg = "RESEND_API_KEY not configured"
        logger.warning(f"{error_msg} - cannot send approval email")
        return {'success': False, 'error': error_msg, 'email_id': None}
    
    resend.api_key = resend_key
    from_email = os.getenv('EMAIL_FROM', "RadInsights <contact@radinsights.xyz>")
    
    # Build details section
    details_html = ""
    if action_details:
        if 'old_role' in action_details and 'new_role' in action_details:
            details_html = f"""
            <p><strong>Role Change:</strong> {action_details.get('old_role', 'Unknown').upper()} → 
               <span style="color: #e96304; font-weight: bold;">{action_details.get('new_role', 'Unknown').upper()}</span></p>
            """
        elif 'target_role' in action_details:
            details_html = f"""
            <p><strong>Target's Current Role:</strong> {action_details.get('target_role', 'Unknown').upper()}</p>
            """
    
    # Create mailto link for easy reply
    reply_subject = f"RE: Approval Code for {action}"
    reply_body = f"Approval Code: {code}%0A%0AThis approves the following action:%0A- {action}%0A- Target: {target_user_name} ({target_user_email})"
    mailto_link = f"mailto:{requesting_admin_email}?subject={reply_subject}&body={reply_body}"
    
    timestamp = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S UTC')
    
    try:
        params = {
            "from": from_email,
            "to": [SUPERADMIN_EMAIL],
            "subject": f"🔐 Admin Action Approval Required: {action}",
            "html": f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; border: 1px solid #e0e0e0; border-radius: 12px; overflow: hidden;">
                <!-- Header -->
                <div style="background: linear-gradient(135deg, #e96304 0%, #c75002 100%); color: white; padding: 20px; text-align: center;">
                    <h2 style="margin: 0;">⚠️ Admin Action Approval Required</h2>
                </div>
                
                <!-- Content -->
                <div style="padding: 25px;">
                    <!-- Request Summary Box -->
                    <div style="background-color: #fff3cd; border: 1px solid #ffc107; border-radius: 8px; padding: 15px; margin-bottom: 20px;">
                        <h3 style="margin: 0 0 10px 0; color: #856404;">📋 Request Summary</h3>
                        <table style="width: 100%; border-collapse: collapse;">
                            <tr>
                                <td style="padding: 5px 0; color: #666;"><strong>Requested By:</strong></td>
                                <td style="padding: 5px 0;">{requesting_admin_name}</td>
                            </tr>
                            <tr>
                                <td style="padding: 5px 0; color: #666;"><strong>Admin Email:</strong></td>
                                <td style="padding: 5px 0;">
                                    <a href="mailto:{requesting_admin_email}" style="color: #5E899E;">{requesting_admin_email}</a>
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 5px 0; color: #666;"><strong>Action Requested:</strong></td>
                                <td style="padding: 5px 0; color: #dc3545; font-weight: bold;">{action}</td>
                            </tr>
                            <tr>
                                <td style="padding: 5px 0; color: #666;"><strong>Target User:</strong></td>
                                <td style="padding: 5px 0;">{target_user_name} ({target_user_email})</td>
                            </tr>
                            <tr>
                                <td style="padding: 5px 0; color: #666;"><strong>Timestamp:</strong></td>
                                <td style="padding: 5px 0;">{timestamp}</td>
                            </tr>
                        </table>
                        {details_html}
                    </div>
                    
                    <!-- Approval Code Box -->
                    <div style="text-align: center; margin: 25px 0;">
                        <p style="margin-bottom: 10px; color: #666;">To <strong>APPROVE</strong> this action, share this code with the requesting admin:</p>
                        <div style="background-color: #2c3e50; color: white; padding: 20px 30px; 
                                    border-radius: 8px; font-size: 32px; letter-spacing: 6px; 
                                    font-family: 'Courier New', monospace; display: inline-block;">
                            {code}
                        </div>
                        <p style="margin-top: 10px; color: #999; font-size: 12px;">
                            Code expires in <strong>24 hours</strong> • Single use only
                        </p>
                    </div>
                    
                    <!-- Quick Reply Button -->
                    <div style="text-align: center; margin: 25px 0;">
                        <a href="{mailto_link}" 
                           style="display: inline-block; background: linear-gradient(135deg, #5E899E 0%, #4a7085 100%); 
                                  color: white; padding: 12px 30px; text-decoration: none; 
                                  border-radius: 6px; font-weight: bold;">
                            📧 Send Approval Code to Admin
                        </a>
                        <p style="margin-top: 10px; color: #666; font-size: 12px;">
                            Click above to send the code directly to {requesting_admin_name}
                        </p>
                    </div>
                    
                    <!-- To Reject -->
                    <div style="background-color: #f8f9fa; border-radius: 8px; padding: 15px; margin-top: 20px;">
                        <p style="margin: 0; color: #666;">
                            <strong>To REJECT:</strong> Simply ignore this email. The code will expire automatically.
                            If you suspect unauthorized activity, investigate the requesting admin's account.
                        </p>
                    </div>
                </div>
                
                <!-- Footer -->
                <div style="background-color: #2c3e50; color: #aaa; padding: 15px; text-align: center; font-size: 12px;">
                    <p style="margin: 0;">RadInsights Admin System</p>
                    <p style="margin: 5px 0 0 0;">This is an automated security notification.</p>
                </div>
            </div>
            {EMAIL_SIGNATURE}
            """
        }
        
        response = resend.Emails.send(params)
        email_id = response.get('id') if isinstance(response, dict) else str(response)
        logger.info(f"Approval email sent to superadmin for '{action}': ID={email_id}")
        return {'success': True, 'error': None, 'email_id': email_id}
        
    except Exception as e:
        error_msg = str(e)
        logger.error(f"Failed to send approval email: {error_msg}", exc_info=True)
        return {'success': False, 'error': error_msg, 'email_id': None}


def send_case_review_notification(case, submitter):
    """Send email to admin when a student submits a case for review."""
    resend_key = os.getenv('RESEND_API_KEY')
    if not resend_key:
        logger.warning("RESEND_API_KEY not configured — skipping review notification")
        return False

    import resend
    resend.api_key = resend_key
    from_email = os.getenv('EMAIL_FROM', "RadInsights <contact@radinsights.xyz>")
    admin_email = os.getenv('SUPERADMIN_EMAIL')
    if not admin_email:
        logger.warning("SUPERADMIN_EMAIL not set — cannot send case submission notification")
        return
    app_url = os.getenv('APP_URL', 'https://www.radinsights.xyz').rstrip('/')
    review_url = f"{app_url}/view-case/{case.id}"

    try:
        params = {
            "from": from_email,
            "to": [admin_email],
            "subject": f"New Case Suggestion: {case.diagnosis[:60]}",
            "html": f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto; border: 1px solid #e0e0e0; border-radius: 12px; overflow: hidden;">
                <div style="background: linear-gradient(135deg, #5E899E 0%, #4a7285 100%); color: white; padding: 20px; text-align: center;">
                    <h2 style="margin: 0;">New Case Suggestion for Review</h2>
                </div>
                <div style="padding: 25px;">
                    <div style="background-color: #f0f8fc; border: 1px solid #5E899E; border-radius: 8px; padding: 15px; margin-bottom: 20px;">
                        <table style="width: 100%; border-collapse: collapse;">
                            <tr><td style="padding: 5px 0; color: #666;"><strong>Diagnosis:</strong></td><td>{case.diagnosis}</td></tr>
                            <tr><td style="padding: 5px 0; color: #666;"><strong>Module:</strong></td><td>{case.module.value if case.module else 'N/A'}</td></tr>
                            <tr><td style="padding: 5px 0; color: #666;"><strong>Body Part:</strong></td><td>{case.body_part.value if case.body_part else 'N/A'}</td></tr>
                            <tr><td style="padding: 5px 0; color: #666;"><strong>Submitted By:</strong></td><td>{submitter.full_name} ({submitter.email})</td></tr>
                            <tr><td style="padding: 5px 0; color: #666;"><strong>Images:</strong></td><td>{len(case.images) if case.images else 0} uploaded</td></tr>
                        </table>
                    </div>
                    <div style="text-align: center; margin: 25px 0;">
                        <a href="{review_url}" style="display: inline-block; background: linear-gradient(135deg, #e96304 0%, #c75002 100%); color: white; padding: 12px 30px; text-decoration: none; border-radius: 6px; font-weight: bold;">Review Case</a>
                    </div>
                </div>
                <div style="background-color: #2c3e50; color: #aaa; padding: 15px; text-align: center; font-size: 12px;">
                    <p style="margin: 0;">RadInsights Admin Notification</p>
                </div>
            </div>
            {EMAIL_SIGNATURE}"""
        }
        response = resend.Emails.send(params)
        logger.info(f"Case review notification sent for case {case.id}: {response}")
        return True
    except Exception as e:
        logger.error(f"Failed to send case review notification: {e}")
        return False


def generate_approval_code():
    """Generate an 8-character alphanumeric approval code"""
    import string
    alphabet = string.ascii_uppercase + string.digits
    return ''.join(secrets.choice(alphabet) for _ in range(8))


# ---------------------------------------------------------------------------
# Signup bot protection (Dec 2026: ~75 bot signups with random names, spam
# links in the name field and throwaway domains). Layers: signed form token
# (scripts that POST directly never get one; submits < 3s after page load are
# rejected), hidden honeypot field, name sanity check, disposable domains.
# ---------------------------------------------------------------------------
import re as _re
import time as _time
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

_REGISTER_TOKEN_SALT = 'register-form-v1'
_REGISTER_MIN_SECONDS = 3
_REGISTER_MAX_AGE = 6 * 3600

_DISPOSABLE_EMAIL_DOMAINS = {
    # seen in our own signups
    'immenseignite.info', 'jxpomup.com', 'merepost.com',
    # common throwaway providers
    'mailinator.com', 'guerrillamail.com', 'guerrillamail.net', 'sharklasers.com',
    'grr.la', '10minutemail.com', 'temp-mail.org', 'tempmail.com', 'tempmail.plus',
    'tmpmail.org', 'yopmail.com', 'trashmail.com', 'getnada.com', 'dispostable.com',
    'maildrop.cc', 'throwawaymail.com', 'fakeinbox.com', 'mohmal.com',
    'emailondeck.com', 'mailnesia.com', 'mintemail.com', 'spamgourmet.com',
    'burnermail.io', 'moakt.com', 'mail.tm', 'tempail.com', 'emailfake.com',
}

_BAD_NAME_RE = _re.compile(
    r'(https?:|://|www\.|\.(com|net|org|cc|ru|xyz|info|io|top)\b|[@*<>{}\[\]|\\#$%^=+~`/]|\d{3,})',
    _re.IGNORECASE)


def _register_serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt=_REGISTER_TOKEN_SALT)


def make_register_token():
    """Signed token embedding the time the signup form was rendered."""
    return _register_serializer().dumps(_time.time())


def _signup_bot_reason(data, email, full_name):
    """Return a short reason string if this signup looks automated, else None."""
    if (data.get('website') or '').strip():
        return 'honeypot'
    token = data.get('form_token') or ''
    if not token:
        return 'no_token'
    try:
        issued = float(_register_serializer().loads(token, max_age=_REGISTER_MAX_AGE))
    except SignatureExpired:
        return 'token_expired'
    except (BadSignature, ValueError, TypeError):
        return 'bad_token'
    if _time.time() - issued < _REGISTER_MIN_SECONDS:
        return 'too_fast'
    if _is_disposable_domain(email):
        return 'disposable_domain'
    if len(full_name) < 2 or len(full_name) > 80 or _BAD_NAME_RE.search(full_name) \
            or not _re.search(r'[^\W\d_]', full_name):
        return 'bad_name'
    return None


_EMAIL_RE = _re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,}")


def _is_disposable_domain(email):
    """Disposable-domain check that also catches subdomains and a trailing dot."""
    domain = email.rsplit('@', 1)[-1].strip().lower().rstrip('.') if '@' in (email or '') else ''
    parts = domain.split('.')
    return any('.'.join(parts[i:]) in _DISPOSABLE_EMAIL_DOMAINS for i in range(len(parts) - 1))


def _email_domain_refused(email):
    """One email-domain policy for every way an address enters the system
    (register, Google sign-up, profile change): disposable domains + admin block list."""
    if _is_disposable_domain(email):
        return True
    try:
        import growth
        return bool(growth.is_domain_blocked(email))
    except Exception:
        return False


def send_verification_email(email, token):
    """Email-address confirmation link (only used when the admin turns on
    'require email verification' on the Growth page). Returns True if sent."""
    try:
        import resend
        resend_key = os.getenv('RESEND_API_KEY')
        if not resend_key:
            logger.warning("RESEND_API_KEY not configured - cannot send verification email")
            return False
        resend.api_key = resend_key
        app_url = os.getenv('APP_URL', 'https://www.radinsights.xyz').rstrip('/')
        verify_url = f"{app_url}{url_for('auth.verify_email', token=token, _external=False)}"
        resend.Emails.send({
            "from": os.getenv('EMAIL_FROM', "RadInsights <contact@radinsights.xyz>"),
            "to": [email],
            "subject": "Confirm your RadInsights email address",
            "html": f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                <h2>Welcome to RadInsights</h2>
                <p>Please confirm your email address to start your free trial of the AI tools.</p>
                <p style="margin: 30px 0;">
                    <a href="{verify_url}" style="background-color: #e96304; color: white; padding: 12px 24px; text-decoration: none; border-radius: 5px; display: inline-block;">
                        Confirm my email
                    </a>
                </p>
                <p style="color: #666;">If you didn't sign up, you can ignore this email.</p>
                {EMAIL_SIGNATURE}
            </div>
            """,
        })
        return True
    except Exception as e:
        logger.warning(f"Verification email not sent: {e}")
        return False


def _growth_after_signup(user, method, source):
    """Attribution + optional verification email after a new account is committed.
    Never raises: a growth problem must not break sign-up."""
    try:
        import growth
        growth.record_signup_source(user.id, method, source or {})
        if method == 'email' and growth.get_setting('require_email_verification'):
            token = growth.create_verify_token(user.id)
            if token:
                send_verification_email(user.email, token)
    except Exception as e:
        logger.warning(f"Growth signup hook skipped: {e}")


def _new_signup_redirect(plan):
    """Where a new account created from a plan link goes: the free trial (default) or checkout."""
    try:
        import growth
        if growth.get_setting('plan_buttons_to') == 'checkout':
            return f'/pricing?plan={plan}'
    except Exception:
        pass
    return '/smart-reporter?welcome=trial'


@auth_bp.route('/verify-email/<token>', methods=['GET'])
def verify_email(token):
    try:
        import growth
        uid = growth.verify_email_token(token)
    except Exception:
        uid = None
    if uid:
        return redirect('/smart-reporter?welcome=verified')
    return redirect('/auth/login?error=verify_link_invalid')


@auth_bp.route('/resend-verification', methods=['POST'])
@login_required
def resend_verification():
    from app import check_rate_limit
    allowed, _ = check_rate_limit(f'user:{current_user.id}', 'auth.resend_verification', max_hits=3, window_seconds=3600)
    if not allowed:
        return jsonify({'error': 'Please wait a little before asking for another link.'}), 429
    try:
        import growth
        if not growth.needs_email_verification(current_user):
            return jsonify({'success': True, 'already_verified': True}), 200
        token = growth.create_verify_token(current_user.id)
        if token and send_verification_email(current_user.email, token):
            return jsonify({'success': True}), 200
    except Exception as e:
        logger.warning(f"Resend verification failed: {e}")
    return jsonify({'error': 'Could not send the email right now. Please try again later.'}), 503


@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    """User registration — rate limited to 5/hour per IP"""
    if request.method == 'POST':
        try:
            # DB-backed rate limit: 5 registrations per hour per IP
            from app import check_rate_limit
            ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
            allowed, remaining = check_rate_limit(ip, 'auth.register', max_hits=5, window_seconds=3600)
            if not allowed:
                return jsonify({'error': 'Too many registration attempts. Please try again later.'}), 429

            # Verify database connection is working
            try:
                test_count = User.query.limit(1).count()
            except Exception as db_error:
                return jsonify({'error': 'Database connection failed. Please try again later.'}), 503
            
            data = request.get_json() if request.is_json else request.form
            email = data.get('email', '').strip().lower()
            password = data.get('password', '')
            full_name = data.get('full_name', '').strip()
            
            # Validation
            if not all([email, password, full_name]):
                return jsonify({'error': 'All fields required'}), 400
            
            if len(password) < 8:
                return jsonify({'error': 'Password must be at least 8 characters'}), 400

            if not _EMAIL_RE.fullmatch(email):
                return jsonify({'error': 'Please enter a valid email address.'}), 400

            try:
                import growth
                if growth.is_domain_blocked(email):
                    logger.warning(f"Signup blocked (admin domain block) ip={ip} email_domain={email.rsplit('@', 1)[-1]}")
                    return jsonify({'error': 'Registration failed. Please try again.'}), 400
            except Exception:
                pass

            bot_reason = _signup_bot_reason(data, email, full_name)
            if bot_reason:
                logger.warning(f"Signup blocked ({bot_reason}) ip={ip} email_domain={email.rsplit('@', 1)[-1]}")
                if bot_reason in ('token_expired', 'too_fast', 'no_token', 'bad_token'):
                    return jsonify({'error': 'Your sign-up form expired. Please refresh the page and try again.'}), 400
                if bot_reason == 'disposable_domain':
                    return jsonify({'error': 'Please use a permanent email address (temporary email services are not accepted).'}), 400
                if bot_reason == 'bad_name':
                    return jsonify({'error': 'Please enter your real name using letters only.'}), 400
                return jsonify({'error': 'Registration failed. Please try again.'}), 400

            # Check if user exists
            existing_user = User.query.filter_by(email=email).first()
            if existing_user:
                return jsonify({'error': 'Email already registered'}), 409
            
            # Check if this is the first user - make them admin
            user_count = User.query.count()
            is_first_user = user_count == 0
            
            # Create user
            user = User(email=email, full_name=full_name)
            user.set_password(password)
            user.trial_started_at = datetime.utcnow()

            if is_first_user:
                user.is_admin = True
                user.role = UserRole.ADMIN
            else:
                user.is_admin = False
                user.role = UserRole.STUDENT
            
            # Add user to session and commit
            db.session.add(user)
            db.session.flush()
            user_id = user.id
            
            try:
                db.session.commit()
            except Exception as commit_error:
                db.session.rollback()
                raise
            
            # Verify user was saved
            db.session.expire_all()
            verified_user = User.query.filter_by(id=user_id).first()
            if not verified_user:
                return jsonify({'error': 'Registration failed. User was not saved to database.'}), 500
            
            if not verified_user.password_hash:
                return jsonify({'error': 'Registration failed. Password was not saved correctly.'}), 500
            
            user = verified_user
            # Stripe customer is created lazily at checkout (_ensure_stripe_customer),
            # not at signup — keeps bot/abandoned accounts out of Stripe.

            # Login user after successful save (don't persist session - require explicit login next time)
            from flask import session as flask_session
            flask_session.permanent = True
            flask_session['last_activity'] = datetime.utcnow().isoformat()
            login_user(user, remember=False)  # New users must explicitly log in next session

            _src = data.get('attribution') if request.is_json else None
            _growth_after_signup(user, 'email', _src if isinstance(_src, dict) else {})
            _plan = (data.get('plan') or '').strip()
            _resp = {'success': True, 'message': 'Registration successful', 'user_id': user.id}
            if _plan in ('standard', 'elite', 'elite_pro'):
                _resp['next_url'] = _new_signup_redirect(_plan)
            return jsonify(_resp), 201
            
        except Exception as e:
            db.session.rollback()
            # Return more detailed error in development, generic in production
            error_msg = 'Registration failed. Please contact administrator or check logs.'
            if os.getenv('FLASK_ENV') == 'development':
                error_msg = f'Registration failed: {str(e)}'
            return jsonify({'error': error_msg}), 500
    
    return render_template('register.html', register_token=make_register_token())


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    """User login"""
    if current_user.is_authenticated:
        # Return JSON for fetch/XHR so client gets JSON instead of following redirect to HTML
        if request.method == 'POST' and (request.is_json or request.headers.get('Accept', '').find('application/json') >= 0):
            return jsonify({'success': True, 'message': 'Already logged in'}), 200
        return redirect(url_for('index'))
    
    if request.method == 'POST':
        # DB-backed rate limit: 10 login attempts per minute per IP
        from app import check_rate_limit
        ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
        allowed, remaining = check_rate_limit(ip, 'auth.login', max_hits=10, window_seconds=60)
        if not allowed:
            return jsonify({'error': 'Too many login attempts. Please try again shortly.'}), 429

        data = request.get_json() if request.is_json else request.form
        email = data.get('email', '').strip().lower()
        password = data.get('password', '')
        remember = data.get('remember', False)

        if not email or not password:
            return jsonify({'error': 'Email and password required'}), 400

        # Query user and ensure password_hash is loaded
        user = User.query.filter_by(email=email).first()

        if not user:
            return jsonify({'error': 'Invalid email or password'}), 401

        # Brute force protection: check account lockout
        if user.locked_until and user.locked_until > datetime.utcnow():
            remaining = int((user.locked_until - datetime.utcnow()).total_seconds() / 60) + 1
            return jsonify({'error': f'Account temporarily locked. Try again in {remaining} minutes.'}), 429

        # Ensure password_hash is loaded
        if not user.password_hash:
            db.session.refresh(user)
            if not user.password_hash:
                return jsonify({'error': 'User account error. Please contact administrator.'}), 500
        
        try:
            password_valid = user.check_password(password)
        except Exception as e:
            return jsonify({'error': 'Authentication error. Please contact administrator.'}), 500
        
        if not password_valid:
            # Increment failed login counter
            user.failed_login_count = (user.failed_login_count or 0) + 1
            user.failed_login_last = datetime.utcnow()
            if user.failed_login_count >= MAX_FAILED_LOGINS:
                user.locked_until = datetime.utcnow() + timedelta(minutes=LOCKOUT_MINUTES)
            try:
                db.session.commit()
            except Exception:
                db.session.rollback()
            return jsonify({'error': 'Invalid email or password'}), 401

        if not user.is_active:
            return jsonify({'error': 'Account is disabled'}), 403
        
        # Check if account is soft-deleted (recoverable)
        if user.is_deleted:
            days_remaining = 0
            deletion_date = None
            
            if user.deleted_at:
                days_since_deletion = (datetime.utcnow() - user.deleted_at).days
                days_remaining = max(0, RECOVERY_PERIOD_DAYS - days_since_deletion)
                deletion_date = user.deleted_at.strftime('%B %d, %Y')
                
                # Check if recovery period expired — auto-purge user data (GDPR right to erasure)
                if days_remaining <= 0:
                    try:
                        from access_control import delete_user_completely
                        delete_user_completely(user.id)
                        logger.info(f"Auto-purged soft-deleted account {user.id} (recovery period expired)")
                    except Exception as purge_err:
                        logger.error(f"Auto-purge failed for user {user.id}: {purge_err}")
                    return jsonify({
                        'error': 'This account has been permanently deleted.',
                        'account_deleted': True,
                        'recoverable': False
                    }), 403
            
            return jsonify({
                'error': 'Account is deactivated',
                'account_deleted': True,
                'recoverable': True,
                'deletion_date': deletion_date,
                'days_remaining': days_remaining,
                'email': user.email
            }), 403
        
        try:
            # Update last login and reset failed login counters
            user.last_login = datetime.utcnow()
            user.failed_login_count = 0
            user.locked_until = None
            db.session.commit()

            # Check if admin has 2FA enabled — require TOTP verification
            # Skip 2FA for local development
            _is_deployed = os.getenv('VERCEL') or os.getenv('VERCEL_ENV')
            if user.role == UserRole.ADMIN and user.totp_enabled and user.totp_secret and _is_deployed:
                from flask import session as flask_session
                flask_session['pending_2fa_user_id'] = user.id
                flask_session['2fa_remember'] = bool(remember)
                flask_session['2fa_request_time'] = datetime.utcnow().isoformat()
                flask_session['2fa_attempts'] = 0
                return jsonify({'requires_2fa': True}), 200

            # Mark session as permanent for session timeout tracking
            from flask import session as flask_session
            flask_session.permanent = True
            # Track last activity time for session timeout
            flask_session['last_activity'] = datetime.utcnow().isoformat()

            # Use user's "Remember Me" preference
            # If remember=False: session expires when browser closes
            # If remember=True: session persists for REMEMBER_COOKIE_DURATION (7 days)
            login_user(user, remember=bool(remember))

            return jsonify({'success': True, 'message': 'Login successful'}), 200
        
        except Exception as e:
            db.session.rollback()
            return jsonify({'error': 'Login failed. Please try again.'}), 500
    
    return render_template('login.html')


@auth_bp.route('/verify-2fa', methods=['GET', 'POST'])
def verify_2fa():
    """Two-factor authentication verification for admin accounts."""
    from flask import session as flask_session

    pending_user_id = flask_session.get('pending_2fa_user_id')
    if not pending_user_id:
        return redirect('/auth/login')

    # Check 5-minute expiry window
    request_time_str = flask_session.get('2fa_request_time')
    if request_time_str:
        request_time = datetime.fromisoformat(request_time_str)
        if datetime.utcnow() - request_time > timedelta(minutes=5):
            flask_session.pop('pending_2fa_user_id', None)
            flask_session.pop('2fa_remember', None)
            flask_session.pop('2fa_request_time', None)
            flask_session.pop('2fa_attempts', None)
            if request.method == 'POST':
                return jsonify({'error': '2FA session expired. Please log in again.'}), 401
            return redirect('/auth/login')

    if request.method == 'GET':
        return render_template('verify_2fa.html')

    # POST — verify the TOTP code
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Invalid request'}), 400

    code = str(data.get('code', '')).strip()
    is_backup_code = len(code) == 8 and all(c in '0123456789abcdef' for c in code.lower())
    is_totp_code = len(code) == 6 and code.isdigit()
    if not code or (not is_totp_code and not is_backup_code):
        return jsonify({'error': 'Please enter a 6-digit code or 8-character backup code'}), 400

    # Check attempt limit
    attempts = flask_session.get('2fa_attempts', 0)
    if attempts >= 5:
        flask_session.pop('pending_2fa_user_id', None)
        flask_session.pop('2fa_remember', None)
        flask_session.pop('2fa_request_time', None)
        flask_session.pop('2fa_attempts', None)
        return jsonify({'error': 'Too many failed attempts. Please log in again.', 'locked': True}), 401

    user = User.query.get(pending_user_id)
    if not user or not user.totp_secret:
        flask_session.pop('pending_2fa_user_id', None)
        return jsonify({'error': 'Invalid session. Please log in again.'}), 401

    import pyotp
    import hashlib
    import json as json_mod

    totp_valid = False
    backup_used = False
    backup_remaining = 0

    if is_totp_code:
        totp = pyotp.TOTP(user.totp_secret)
        totp_valid = totp.verify(code, valid_window=2)

    if not totp_valid and is_backup_code and user.totp_backup_codes:
        # Try backup code
        code_hash = hashlib.sha256(code.lower().encode()).hexdigest()
        try:
            stored_hashes = json_mod.loads(user.totp_backup_codes)
            if code_hash in stored_hashes:
                stored_hashes.remove(code_hash)
                user.totp_backup_codes = json_mod.dumps(stored_hashes) if stored_hashes else None
                db.session.commit()
                totp_valid = True
                backup_used = True
                backup_remaining = len(stored_hashes)
        except (json_mod.JSONDecodeError, TypeError):
            pass

    if not totp_valid:
        flask_session['2fa_attempts'] = attempts + 1
        remaining = 5 - (attempts + 1)
        return jsonify({
            'error': f'Invalid code. {remaining} attempt{"s" if remaining != 1 else ""} remaining.',
            'remaining': remaining
        }), 401

    # 2FA verified — complete login
    remember = flask_session.get('2fa_remember', False)
    flask_session.pop('pending_2fa_user_id', None)
    flask_session.pop('2fa_remember', None)
    flask_session.pop('2fa_request_time', None)
    flask_session.pop('2fa_attempts', None)

    flask_session.permanent = True
    flask_session['last_activity'] = datetime.utcnow().isoformat()
    login_user(user, remember=bool(remember))

    logger.info(f'Admin 2FA verified for user {user.email}')
    response = {'success': True, 'message': 'Login successful'}
    if backup_used:
        response['warning'] = f'Logged in with backup code. {backup_remaining} code{"s" if backup_remaining != 1 else ""} remaining.'
        response['backup_used'] = True
        response['backup_remaining'] = backup_remaining
    return jsonify(response), 200


@auth_bp.route('/session/refresh', methods=['POST'])
@login_required
def refresh_session():
    """
    Refresh user session and update last activity time
    This extends the session lifetime and reloads user data from database
    """
    try:
        from flask import session as flask_session
        from datetime import datetime, timedelta

        # Check expiry BEFORE updating last_activity — if the user was
        # truly idle for >30 min the session should expire, not be silently
        # extended.  (The old code set last_activity first, making the
        # expiry check below dead code.)
        last_activity_str = flask_session.get('last_activity')
        if last_activity_str:
            try:
                last_activity = datetime.fromisoformat(last_activity_str)
                time_since_activity = datetime.utcnow() - last_activity
                if time_since_activity > timedelta(seconds=1800):
                    logout_user()
                    return jsonify({
                        'success': False,
                        'expired': True,
                        'message': 'Session expired due to inactivity'
                    }), 401
            except (ValueError, TypeError):
                pass  # Bad timestamp — will be reset below

        # Session is still valid — refresh it
        flask_session['last_activity'] = datetime.utcnow().isoformat()
        flask_session.permanent = True

        # Reload user from database to get latest role/permissions
        db.session.refresh(current_user)

        return jsonify({
            'success': True,
            'user': {
                'id': current_user.id,
                'email': current_user.email,
                'role': current_user.role.value if current_user.role else 'student',
                'is_admin': current_user.role == UserRole.ADMIN if current_user.role else False
            },
            'last_activity': flask_session.get('last_activity')
        }), 200

    except Exception as e:
        pass  # Session refresh failed, non-critical
        return jsonify({'error': 'Failed to refresh session'}), 500


@auth_bp.route('/session/status', methods=['GET'])
@login_required
def session_status():
    """Get current session status and time remaining"""
    try:
        from flask import session as flask_session
        from datetime import datetime, timedelta
        
        last_activity_str = flask_session.get('last_activity')
        if not last_activity_str:
            return jsonify({
                'authenticated': True,
                'time_remaining': 1800,  # 30 minutes in seconds
                'expires_at': None
            }), 200
        
        last_activity = datetime.fromisoformat(last_activity_str)
        expires_at = last_activity + timedelta(seconds=1800)
        time_remaining = (expires_at - datetime.utcnow()).total_seconds()
        
        return jsonify({
            'authenticated': True,
            'time_remaining': max(0, int(time_remaining)),
            'expires_at': expires_at.isoformat(),
            'last_activity': last_activity_str
        }), 200
        
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@auth_bp.route('/logout', methods=['POST'])
@login_required
def logout():
    """User logout"""
    logout_user()
    return jsonify({'success': True, 'message': 'Logged out'}), 200


@auth_bp.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Request password recovery"""
    if request.method == 'POST':
        try:
            # DB-backed rate limit: 5 forgot-password requests per hour per IP
            from app import check_rate_limit
            ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
            allowed, remaining = check_rate_limit(ip, 'auth.forgot_password', max_hits=5, window_seconds=3600)
            if not allowed:
                return jsonify({'error': 'Too many requests. Please try again later.'}), 429

            logger.debug("Forgot password - processing request")
            data = request.get_json() if request.is_json else request.form
            email = data.get('email', '').strip().lower()
            logger.debug(f"Forgot password - email: {email}")
            
            if not email:
                return jsonify({'error': 'Email required'}), 400
            
            user = User.query.filter_by(email=email).first()
            logger.debug(f"Forgot password - user found: {user is not None}")
            
            if user:
                # Generate recovery token
                logger.debug("Generating recovery token...")
                token = user.generate_recovery_token()
                logger.debug("Token generated, committing to DB...")
                db.session.commit()
                logger.debug("Token saved to DB")
                
                # Send email
                try:
                    logger.debug("Attempting to send recovery email...")
                    email_sent = send_recovery_email(email, token)
                    logger.debug(f"Email sent result: {email_sent}")

                    if not email_sent:
                        logger.warning(f"Recovery email failed to send for {email}")
                except Exception as email_error:
                    logger.error(f"Email sending exception for {email}: {email_error}", exc_info=True)
            
            # Always return success (don't reveal if email exists or not)
            logger.debug("Returning success response")
            return jsonify({'success': True, 'message': 'If an account with that email exists, you will receive a recovery link shortly.'}), 200
            
        except Exception as e:
            logger.error(f"Forgot password error: {e}", exc_info=True)
            db.session.rollback()
            return jsonify({'error': 'An error occurred. Please try again.'}), 500
    
    return render_template('forgot_password.html')



@auth_bp.route('/reset-password/<token>', methods=['GET', 'POST'])
def reset_password(token):
    """Reset password with token"""
    try:
        logger.debug(f"Reset password page accessed with token: {token[:20]}...")

        user = User.query.filter_by(recovery_token=token).first()

        if not user:
            logger.debug("Reset password: No user found for token")
            return render_template('reset_password_expired.html'), 401

        logger.debug(f"Reset password: User found - {user.email}")

        if not user.verify_recovery_token(token):
            logger.debug(f"Reset password: Token verification failed for {user.email}")
            logger.debug(f"Token expires: {user.recovery_token_expires}, Now: {datetime.utcnow()}")
            return render_template('reset_password_expired.html'), 401

        logger.debug("Reset password: Token valid, showing reset form")
        
        if request.method == 'POST':
            data = request.get_json() if request.is_json else request.form
            new_password = data.get('password', '')
            
            if not new_password or len(new_password) < 8:
                return jsonify({'error': 'Password must be at least 8 characters'}), 400
            
            # Set new password
            user.set_password(new_password)
            user.clear_recovery_token()
            db.session.commit()
            
            login_user(user)
            return jsonify({'success': True, 'message': 'Password reset successful'}), 200
        
        return render_template('reset_password.html', token=token)
        
    except Exception as e:
        logger.error(f"Reset password error: {e}", exc_info=True)
        return render_template('reset_password_expired.html'), 500


@auth_bp.route('/profile', methods=['GET'])
@login_required
def profile():
    """Get current user profile"""
    # Return HTML page if requested via browser, JSON for API
    if request.headers.get('Accept') == 'application/json':
        return jsonify({
            'id': current_user.id,
            'email': current_user.email,
            'full_name': current_user.full_name,
            'created_at': current_user.created_at.isoformat(),
            'last_login': current_user.last_login.isoformat() if current_user.last_login else None
        }), 200
    
    # Compute trial days remaining for profile template
    trial_days_left = None
    tier = getattr(current_user, 'subscription_tier', 'free') or 'free'
    if tier == 'free' and current_user.trial_started_at is not None:
        try:
            from reporting_routes import effective_limits
            _l, _exp, trial_end = effective_limits(current_user)
            trial_days_left = 0 if _exp else max(0, (trial_end - datetime.utcnow()).days)
        except Exception:
            remaining = (datetime.utcnow() - current_user.trial_started_at).days
            trial_days_left = max(0, 7 - remaining)

    # Return HTML profile page
    return render_template('profile.html', user=current_user, trial_days_left=trial_days_left)



@auth_bp.route('/logout-redirect', methods=['GET'])
def logout_redirect():
    """Logout and redirect to login page"""
    logout_user()
    return redirect(url_for('auth.login'))


@auth_bp.route('/account-deactivated', methods=['GET'])
def account_deactivated_page():
    """Show account deactivated/recovery page"""
    return render_template('account_deactivated.html')


# ==================== GOOGLE OAUTH 2.0 ====================

GOOGLE_AUTH_URL = 'https://accounts.google.com/o/oauth2/v2/auth'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
GOOGLE_USERINFO_URL = 'https://www.googleapis.com/oauth2/v2/userinfo'


@auth_bp.route('/google', methods=['GET'])
def google_login():
    """Initiate Google OAuth 2.0 flow"""
    client_id = os.getenv('GOOGLE_CLIENT_ID')
    if not client_id:
        logger.error("GOOGLE_CLIENT_ID not configured")
        return redirect('/auth/login?error=google_not_configured')

    # Preserve plan param through OAuth flow
    plan = request.args.get('plan', '')
    if plan in ('standard', 'elite', 'elite_pro'):
        session['pending_plan'] = plan
    # First-touch attribution (utm_* / referrer host), cleaned before storing
    try:
        import growth
        _att = growth.clean_source({k: request.args.get(k) for k in
                                    ('utm_source', 'utm_medium', 'utm_campaign', 'referrer_host', 'landing_path')})
        if _att:
            session['pending_attribution'] = _att
    except Exception:
        pass

    # CSRF state token
    state = secrets.token_urlsafe(32)
    session['google_oauth_state'] = state

    # Build redirect URI
    app_url = os.getenv('APP_URL', 'https://www.radinsights.xyz').rstrip('/')
    redirect_uri = f"{app_url}/auth/google/callback"

    from urllib.parse import urlencode
    params = {
        'client_id': client_id,
        'redirect_uri': redirect_uri,
        'response_type': 'code',
        'scope': 'openid email profile',
        'state': state,
        'access_type': 'online',
        'prompt': 'select_account',
    }
    return redirect(f"{GOOGLE_AUTH_URL}?{urlencode(params)}")


@auth_bp.route('/google/callback', methods=['GET'])
def google_callback():
    """Handle Google OAuth 2.0 callback"""
    error = request.args.get('error')
    if error:
        logger.warning(f"Google OAuth error: {error}")
        return redirect('/auth/login?error=google_auth_cancelled')

    # Verify CSRF state
    state = request.args.get('state')
    stored_state = session.pop('google_oauth_state', None)
    if not state or state != stored_state:
        logger.warning("Google OAuth state mismatch")
        return redirect('/auth/login?error=google_auth_failed')

    code = request.args.get('code')
    if not code:
        return redirect('/auth/login?error=google_auth_failed')

    client_id = os.getenv('GOOGLE_CLIENT_ID')
    client_secret = os.getenv('GOOGLE_CLIENT_SECRET')
    app_url = os.getenv('APP_URL', 'https://www.radinsights.xyz').rstrip('/')
    redirect_uri = f"{app_url}/auth/google/callback"

    # Exchange code for tokens
    try:
        token_resp = http_requests.post(GOOGLE_TOKEN_URL, data={
            'code': code,
            'client_id': client_id,
            'client_secret': client_secret,
            'redirect_uri': redirect_uri,
            'grant_type': 'authorization_code',
        }, timeout=10)

        if token_resp.status_code != 200:
            logger.error(f"Google token exchange failed: {token_resp.status_code} {token_resp.text[:200]}")
            return redirect('/auth/login?error=google_auth_failed')

        token_data = token_resp.json()
        access_token = token_data.get('access_token')
        if not access_token:
            logger.error("No access_token in Google response")
            return redirect('/auth/login?error=google_auth_failed')

    except Exception as e:
        logger.error(f"Google token exchange exception: {e}")
        return redirect('/auth/login?error=google_auth_failed')

    # Fetch user info
    try:
        userinfo_resp = http_requests.get(GOOGLE_USERINFO_URL, headers={
            'Authorization': f'Bearer {access_token}'
        }, timeout=10)

        if userinfo_resp.status_code != 200:
            logger.error(f"Google userinfo failed: {userinfo_resp.status_code}")
            return redirect('/auth/login?error=google_auth_failed')

        userinfo = userinfo_resp.json()
    except Exception as e:
        logger.error(f"Google userinfo exception: {e}")
        return redirect('/auth/login?error=google_auth_failed')

    google_id = userinfo.get('id')
    email = (userinfo.get('email') or '').strip().lower()
    name = userinfo.get('name') or email.split('@')[0]
    picture = userinfo.get('picture')
    verified_email = userinfo.get('verified_email', False)

    if not google_id or not email:
        logger.error("Missing google_id or email from Google userinfo")
        return redirect('/auth/login?error=google_auth_failed')

    if not verified_email:
        logger.warning(f"Google email not verified: {email}")
        return redirect('/auth/login?error=google_email_not_verified')

    # Look up user by google_id or email
    _new_signup = False
    user = User.query.filter_by(google_id=google_id).first()
    if not user:
        user = User.query.filter_by(email=email).first()

    try:
        if user:
            # Existing user — link google_id if not already set
            if not user.google_id:
                user.google_id = google_id
            # Update profile picture if user doesn't have one
            if not user.profile_picture and picture:
                user.profile_picture = picture
            user.last_login = datetime.utcnow()
            db.session.commit()
        else:
            # New user — same email-domain policy as /register
            if _email_domain_refused(email):
                logger.warning(f"Google signup blocked (email domain policy) email_domain={email.rsplit('@', 1)[-1]}")
                return redirect('/auth/login?error=google_auth_failed')
            # New user — auto-create as student
            user = User(
                email=email,
                full_name=name,
                google_id=google_id,
                role=UserRole.STUDENT,
                is_admin=False,
                is_active=True,
            )
            user.trial_started_at = datetime.utcnow()
            # Set unusable password (random hash — cannot be used for password login)
            from werkzeug.security import generate_password_hash
            user.password_hash = generate_password_hash(secrets.token_hex(32))
            if picture:
                user.profile_picture = picture
            user.last_login = datetime.utcnow()
            db.session.add(user)
            db.session.commit()
            _new_signup = True
            # Stripe customer is created lazily at checkout, not at signup.

        # Check soft-deleted account
        if user.is_deleted:
            return redirect('/auth/login?error=account_deactivated')

        if not user.is_active:
            return redirect('/auth/login?error=account_disabled')

        # Admin with 2FA — require TOTP verification (skip locally)
        _is_deployed = os.getenv('VERCEL') or os.getenv('VERCEL_ENV')
        if user.role == UserRole.ADMIN and user.totp_enabled and user.totp_secret and _is_deployed:
            from flask import session as flask_session
            flask_session['pending_2fa_user_id'] = user.id
            flask_session['2fa_remember'] = False
            flask_session['2fa_request_time'] = datetime.utcnow().isoformat()
            flask_session['2fa_attempts'] = 0
            return redirect('/auth/verify-2fa')

        # Normal login
        from flask import session as flask_session
        flask_session.permanent = True
        flask_session['last_activity'] = datetime.utcnow().isoformat()
        login_user(user, remember=False)

        logger.info(f"Google OAuth login successful for {email}")
        pending_plan = session.pop('pending_plan', None)
        _att = session.pop('pending_attribution', None)
        if _new_signup:
            _growth_after_signup(user, 'google', _att or {})
        if pending_plan and _new_signup:
            # New account: start the free trial in the product, not on a payment page (admin-switchable).
            return redirect(_new_signup_redirect(pending_plan))
        if pending_plan:
            return redirect(f'/pricing?plan={pending_plan}')
        return redirect('/')

    except Exception as e:
        db.session.rollback()
        logger.error(f"Google OAuth DB error: {e}", exc_info=True)
        return redirect('/auth/login?error=google_auth_failed')


# ==================== STUDENT ACCOUNT SOFT DELETE & RECOVERY ====================


@auth_bp.route('/account/soft-delete', methods=['POST'])
@login_required
def soft_delete_account():
    """
    Soft delete the current user's account (students only).
    Account can be recovered within 31 days.
    """
    try:
        # Only students can self-delete
        if current_user.role != UserRole.STUDENT:
            return jsonify({'error': 'Only student accounts can be self-deleted. Contact support for other account types.'}), 403
        
        # Check if already deleted
        if current_user.is_deleted:
            return jsonify({'error': 'Account is already deactivated'}), 400
        
        # Cancel active Stripe subscription if present
        if current_user.stripe_customer_id:
            try:
                import stripe as _stripe
                _stripe.api_key = os.environ.get('STRIPE_SECRET_KEY')
                if _stripe.api_key:
                    subs = _stripe.Subscription.list(customer=current_user.stripe_customer_id, status='active', limit=10)
                    for sub in subs.data:
                        _stripe.Subscription.cancel(sub.id)
                        logger.info(f"Cancelled Stripe subscription {sub.id} for soft-deleted user {current_user.email}")
            except Exception as stripe_err:
                logger.error(f"Stripe cancellation error during soft-delete: {stripe_err}")

        # Clear subscription (this is permanent - not restored on recovery)
        from models import SubscriptionStatus, PaymentStatus
        current_user.subscription_status = SubscriptionStatus.CANCELED
        current_user.payment_status = PaymentStatus.NO_SUBSCRIPTION
        current_user.subscription_end_date = datetime.utcnow()

        # Clear encrypted tokens and connected service data
        for attr in ['notion_access_token', 'notion_workspace_id', 'anki_api_key', 'sciencedirect_session_cookies']:
            if hasattr(current_user, attr):
                setattr(current_user, attr, None)
        for attr in ['notion_connected_at', 'anki_connected_at', 'sciencedirect_connected_at']:
            if hasattr(current_user, attr):
                setattr(current_user, attr, None)

        # Mark as soft deleted
        current_user.is_deleted = True
        current_user.deleted_at = datetime.utcnow()
        current_user.deleted_by_user_id = current_user.id  # Self-deleted
        
        db.session.commit()
        
        # Log the deletion
        logger.info(f"User {current_user.email} soft-deleted their account")
        
        return jsonify({
            'success': True,
            'message': 'Account deactivated. You can recover within 30 days.',
            'recovery_deadline': (datetime.utcnow() + timedelta(days=RECOVERY_PERIOD_DAYS)).isoformat()
        }), 200
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Soft delete error: {e}")
        return jsonify({'error': 'Failed to delete account'}), 500


def send_recovery_code_email(email, code, request_metadata=None):
    """Send account recovery code email"""
    import resend
    
    resend_key = os.getenv('RESEND_API_KEY')
    if not resend_key:
        logger.warning("RESEND_API_KEY not configured")
        return False
    
    resend.api_key = resend_key
    from_email = os.getenv('EMAIL_FROM', "RadInsights <contact@radinsights.xyz>")
    
    metadata_html = ""
    if request_metadata:
        metadata_html = f"<p><small>Request IP: {request_metadata.get('ip', 'Unknown')}<br>Device: {request_metadata.get('user_agent', 'Unknown')[:50]}...</small></p>"
    
    try:
        params = {
            "from": from_email,
            "to": [email],
            "subject": "Account Recovery Request – RadInsights",
            "html": f"""
            <div style="font-family: Arial, sans-serif; max-width: 600px; margin: 0 auto;">
                <h2 style="color: #5E899E;">Account Recovery Request</h2>
                
                <p>We received a request to recover your account.</p>
                
                <div style="background-color: #f8f9fa; padding: 15px; border-radius: 8px; margin: 20px 0;">
                    <p><strong>Account details:</strong></p>
                    <ul>
                        <li>Email: {email}</li>
                        <li>Request date: {datetime.utcnow().strftime('%B %d, %Y at %H:%M UTC')}</li>
                    </ul>
                    {metadata_html}
                </div>
                
                <p><strong>Your recovery code:</strong></p>
                
                <div style="background-color: #2c3e50; color: white; padding: 20px; text-align: center; 
                            border-radius: 8px; margin: 20px 0; font-size: 32px; letter-spacing: 6px; font-family: monospace;">
                    {code}
                </div>
                
                <p style="color: #666;">If this was not you, you can safely ignore this email.</p>
                <p style="color: #dc3545; font-size: 12px;"><strong>This code will expire in 15 minutes.</strong></p>
                {EMAIL_SIGNATURE}
            </div>
            """
        }
        
        response = resend.Emails.send(params)
        logger.info(f"Recovery code sent to {email}: {response}")
        return True

    except Exception as e:
        logger.error(f"Failed to send recovery code: {e}")
        return False


@auth_bp.route('/account/request-recovery', methods=['POST'])
def request_account_recovery():
    """
    Request a recovery code for a soft-deleted account.
    Rate limited to prevent abuse.
    """
    try:
        data = request.get_json() or {}
        email = data.get('email', '').strip().lower()
        
        if not email:
            return jsonify({'error': 'Email required'}), 400
        
        # Find the user
        user = User.query.filter_by(email=email).first()
        
        if not user:
            # Don't reveal if email exists
            return jsonify({'success': True, 'message': 'If the account exists and is recoverable, a code has been sent.'}), 200
        
        if not user.is_deleted:
            # Account is active - shouldn't be trying to recover
            return jsonify({'error': 'This account is active. Please login normally.'}), 400
        
        # Check if recovery period has expired
        if user.deleted_at:
            days_since_deletion = (datetime.utcnow() - user.deleted_at).days
            if days_since_deletion >= RECOVERY_PERIOD_DAYS:
                return jsonify({'error': 'Recovery period has expired. This account cannot be recovered.'}), 400
        
        # Rate limiting - check recent recovery code requests
        from models import AccountRecoveryCode
        recent_codes = AccountRecoveryCode.query.filter(
            AccountRecoveryCode.user_id == user.id,
            AccountRecoveryCode.created_at > datetime.utcnow() - timedelta(minutes=5)
        ).count()
        
        if recent_codes >= 3:
            return jsonify({'error': 'Too many recovery attempts. Please wait 5 minutes.'}), 429
        
        # Generate recovery code
        import string
        alphabet = string.ascii_uppercase + string.digits
        code = ''.join(secrets.choice(alphabet) for _ in range(8))
        
        # Store the code
        recovery_code = AccountRecoveryCode(
            code=code,
            user_id=user.id,
            request_ip=request.remote_addr,
            request_user_agent=request.headers.get('User-Agent', '')[:500],
            expires_at=datetime.utcnow() + timedelta(minutes=15)
        )
        db.session.add(recovery_code)
        db.session.commit()
        
        # Send email
        metadata = {
            'ip': request.remote_addr,
            'user_agent': request.headers.get('User-Agent', '')
        }
        email_sent = send_recovery_code_email(email, code, metadata)
        
        if not email_sent:
            return jsonify({'error': 'Failed to send recovery email. Please try again.'}), 500
        
        # Calculate days remaining
        days_remaining = RECOVERY_PERIOD_DAYS - (datetime.utcnow() - user.deleted_at).days if user.deleted_at else RECOVERY_PERIOD_DAYS
        
        return jsonify({
            'success': True,
            'message': 'Recovery code sent to your email.',
            'days_remaining': days_remaining
        }), 200
        
    except Exception as e:
        logger.error(f"Request recovery error: {e}", exc_info=True)
        return jsonify({'error': 'An error occurred'}), 500


@auth_bp.route('/account/verify-recovery', methods=['POST'])
def verify_recovery_code():
    """
    Verify a recovery code and return a recovery token.
    User must then set a new password.
    """
    try:
        data = request.get_json() or {}
        email = data.get('email', '').strip().lower()
        code = data.get('code', '').strip().upper()
        
        if not email or not code:
            return jsonify({'error': 'Email and code required'}), 400
        
        # Find the user
        user = User.query.filter_by(email=email).first()
        if not user or not user.is_deleted:
            return jsonify({'error': 'Invalid recovery request'}), 400
        
        # Find the recovery code
        from models import AccountRecoveryCode
        recovery = AccountRecoveryCode.query.filter_by(
            user_id=user.id,
            code=code
        ).first()
        
        if not recovery:
            return jsonify({'error': 'Invalid recovery code'}), 400
        
        # Record the attempt
        recovery.record_attempt()
        db.session.commit()
        
        # Check if too many attempts
        if recovery.attempts > 5:
            return jsonify({'error': 'Too many attempts. Please request a new code.'}), 429
        
        if not recovery.is_valid():
            return jsonify({'error': 'Recovery code expired. Please request a new one.'}), 400
        
        # Mark code as used
        recovery.mark_used()
        
        # Generate a recovery token for password reset
        recovery_token = secrets.token_urlsafe(32)
        user.recovery_token = recovery_token
        user.recovery_token_expires = datetime.utcnow() + timedelta(hours=1)
        
        db.session.commit()
        
        logger.info(f"Recovery code verified for {email}")
        
        return jsonify({
            'success': True,
            'recovery_token': recovery_token,
            'message': 'Code verified. Please set a new password.'
        }), 200
        
    except Exception as e:
        logger.error(f"Verify recovery error: {e}")
        return jsonify({'error': 'An error occurred'}), 500


@auth_bp.route('/account/complete-recovery', methods=['POST'])
def complete_account_recovery():
    """
    Complete account recovery by setting a new password.
    This reactivates the account.
    """
    try:
        data = request.get_json() or {}
        recovery_token = data.get('recovery_token', '')
        new_password = data.get('new_password', '')
        
        if not recovery_token or not new_password:
            return jsonify({'error': 'Recovery token and new password required'}), 400
        
        if len(new_password) < 8:
            return jsonify({'error': 'Password must be at least 8 characters'}), 400
        
        # Find user by recovery token
        user = User.query.filter_by(recovery_token=recovery_token).first()
        
        if not user:
            return jsonify({'error': 'Invalid recovery token'}), 400
        
        # Check token expiry
        if not user.recovery_token_expires or user.recovery_token_expires < datetime.utcnow():
            return jsonify({'error': 'Recovery token expired. Please start over.'}), 400
        
        # Check password is not the same as before
        if user.check_password(new_password):
            return jsonify({'error': 'New password cannot be the same as your previous password'}), 400
        
        # Reactivate account
        user.is_deleted = False
        user.deleted_at = None
        user.deleted_by_user_id = None
        
        # Set new password
        user.set_password(new_password)
        
        # Clear recovery token
        user.recovery_token = None
        user.recovery_token_expires = None
        
        # Note: Subscription is NOT restored (as per spec)
        
        db.session.commit()
        
        logger.info(f"Account recovered successfully for {user.email}")
        
        # Log the user in
        login_user(user)
        
        return jsonify({
            'success': True,
            'message': 'Account recovered successfully!',
            'subscription_note': 'Your previous subscription was not restored.'
        }), 200
        
    except Exception as e:
        db.session.rollback()
        logger.error(f"Complete recovery error: {e}")
        return jsonify({'error': 'An error occurred'}), 500



# ==================== ADMIN USER MANAGEMENT ====================

@auth_bp.route('/admin/promote-user', methods=['POST'])
@login_required
def promote_user():
    """Promote a user to admin - only accessible by existing admins"""
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    data = request.get_json()
    user_email = data.get('email', '').strip().lower()
    
    if not user_email:
        return jsonify({'error': 'Email required'}), 400
    
    user = User.query.filter_by(email=user_email).first()
    
    if not user:
        return jsonify({'error': 'User not found'}), 404
    
    if user.is_admin:
        return jsonify({'message': 'User is already an admin'}), 200
    
    user.is_admin = True
    db.session.commit()
    
    
    return jsonify({'success': True, 'message': f'User {user_email} promoted to admin'}), 200


@auth_bp.route('/admin/list-users', methods=['GET'])
@login_required  
def list_users():
    """List all users with their admin status - admin only"""
    if current_user.role != UserRole.ADMIN:
        return jsonify({'error': 'Admin access required'}), 403
    
    users = User.query.order_by(User.created_at).all()
    
    return jsonify({
        'users': [{
            'id': u.id,
            'email': u.email,
            'full_name': u.full_name,
            'is_admin': u.is_admin,
            'created_at': u.created_at.isoformat() if u.created_at else None
        } for u in users]
    }), 200

# ==================== PROFILE MANAGEMENT ====================

@auth_bp.route('/profile/picture', methods=['POST'])
@login_required
def upload_profile_picture():
    """Upload profile picture - stores in Cloudinary"""
    try:
        data = request.get_json()
        picture_base64 = data.get('picture')
        
        if not picture_base64:
            return jsonify({'error': 'No picture provided'}), 400
        
        # Validate base64 format
        if not picture_base64.startswith('data:image/'):
            return jsonify({'error': 'Invalid image format'}), 400
        
        # Delete old Cloudinary image if exists
        if current_user.profile_picture_public_id:
            try:
                cloudinary.uploader.destroy(current_user.profile_picture_public_id)
            except Exception:
                pass  # Ignore deletion errors for old image
        
        # Upload to Cloudinary
        upload_result = cloudinary.uploader.upload(
            picture_base64,
            folder='frcr_revision/frcr_profile',
            resource_type='image',
            transformation=[
                {'width': 200, 'height': 200, 'crop': 'fill', 'gravity': 'face'},
                {'quality': 'auto', 'fetch_format': 'auto'}
            ]
        )
        
        # Store Cloudinary URL instead of base64
        current_user.profile_picture = upload_result['secure_url']
        current_user.profile_picture_public_id = upload_result['public_id']
        db.session.commit()
        
        return jsonify({
            'success': True, 
            'message': 'Profile picture updated',
            'picture_url': upload_result['secure_url']
        }), 200
    
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': f'Failed to upload picture: {str(e)}'}), 500


@auth_bp.route('/profile/picture', methods=['DELETE'])
@login_required
def remove_profile_picture():
    """Remove profile picture - cleans up Cloudinary"""
    try:
        # Delete from Cloudinary if applicable
        if current_user.profile_picture_public_id:
            try:
                cloudinary.uploader.destroy(current_user.profile_picture_public_id)
            except Exception:
                pass  # Log but don't fail
        
        current_user.profile_picture = None
        current_user.profile_picture_public_id = None
        db.session.commit()
        
        return jsonify({'success': True, 'message': 'Profile picture removed'}), 200
    
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Failed to remove picture'}), 500


@auth_bp.route('/profile/update', methods=['POST'])
@login_required
def update_profile():
    """Update user profile (name, email, and public display name)"""
    try:
        data = request.get_json()
        full_name = data.get('full_name', '').strip()
        email = data.get('email', '').strip().lower()
        public_display_name = data.get('public_display_name', '').strip() if data.get('public_display_name') else None
        
        if not full_name or not email:
            return jsonify({'error': 'Name and email are required'}), 400
        
        # Validate public_display_name if provided
        if public_display_name:
            if len(public_display_name) < 2 or len(public_display_name) > 30:
                return jsonify({'error': 'Public name must be 2-30 characters'}), 400
            # Only allow letters, numbers, and spaces (no HTML, no emails)
            import re
            if not re.match(r'^[a-zA-Z0-9 ]+$', public_display_name):
                return jsonify({'error': 'Public name can only contain letters, numbers, and spaces'}), 400
            if '@' in public_display_name:
                return jsonify({'error': 'Public name cannot contain email addresses'}), 400
            # Block impersonation of staff/system names
            _blocked = {'admin', 'administrator', 'moderator', 'support', 'system', 'radinsights', 'staff', 'superadmin'}
            if public_display_name.lower().strip() in _blocked:
                return jsonify({'error': 'This display name is reserved'}), 400

        # Email change: rate-limit first (every attempt counts, so the "in use" answer
        # can't be used to probe addresses), then format, domain policy, uniqueness.
        _email_changed = email != current_user.email
        if _email_changed:
            from app import check_rate_limit
            _ok, _ = check_rate_limit(f'user:{current_user.id}', 'auth.email_change',
                                      max_hits=5, window_seconds=3600)
            if not _ok:
                return jsonify({'error': 'Too many email changes. Please try again later.'}), 429
            if not _EMAIL_RE.fullmatch(email or ''):
                return jsonify({'error': 'Please enter a valid email address.'}), 400
            if _email_domain_refused(email):
                return jsonify({'error': 'Please use a different email address.'}), 400
            existing = User.query.filter_by(email=email).first()
            if existing:
                return jsonify({'error': 'Email already in use'}), 409

        current_user.full_name = full_name
        current_user.email = email
        current_user.public_display_name = public_display_name if public_display_name else None

        if _email_changed:
            # A new address is unverified until its own link is clicked. The reset commits in
            # the same transaction as the email change; if it can't be written while
            # verification is required, the change is refused rather than left verified.
            _reset_ok = False
            try:
                import growth
                _reset_ok = growth.reset_email_verification(current_user.id)
                _required = bool(growth.get_setting('require_email_verification'))
            except Exception:
                _required = False
            if not _reset_ok and _required:
                db.session.rollback()
                return jsonify({'error': 'Could not change your email right now. Please try again later.'}), 503
        db.session.commit()

        if _email_changed:
            try:
                import growth
                if growth.get_setting('require_email_verification'):
                    _tok = growth.create_verify_token(current_user.id)
                    if _tok:
                        send_verification_email(current_user.email, _tok)
            except Exception as _ve:
                logger.warning(f"Email-change verification reset skipped: {_ve}")
        
        return jsonify({
            'success': True, 
            'message': 'Profile updated',
            'display_name': current_user.get_display_name()
        }), 200
    
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Failed to update profile'}), 500


@auth_bp.route('/profile/display-name', methods=['POST'])
@login_required
def update_display_name():
    """Update public display name only (for forum inline editing)"""
    try:
        data = request.get_json()
        public_display_name = data.get('public_display_name', '').strip() if data.get('public_display_name') else None
        
        # Validate public_display_name if provided
        if public_display_name:
            if len(public_display_name) < 2 or len(public_display_name) > 30:
                return jsonify({'error': 'Public name must be 2-30 characters'}), 400
            # Only allow letters, numbers, and spaces (no HTML, no emails)
            import re
            if not re.match(r'^[a-zA-Z0-9 ]+$', public_display_name):
                return jsonify({'error': 'Public name can only contain letters, numbers, and spaces'}), 400
            if '@' in public_display_name:
                return jsonify({'error': 'Public name cannot contain email addresses'}), 400
            # Block impersonation of staff/system names
            _blocked = {'admin', 'administrator', 'moderator', 'support', 'system', 'radinsights', 'staff', 'superadmin'}
            if public_display_name.lower().strip() in _blocked:
                return jsonify({'error': 'This display name is reserved'}), 400

        current_user.public_display_name = public_display_name if public_display_name else None
        db.session.commit()

        return jsonify({
            'success': True,
            'message': 'Display name updated',
            'display_name': current_user.get_display_name()
        }), 200
    
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Failed to update display name'}), 500


@auth_bp.route('/profile/password', methods=['POST'])
@login_required
def change_password():
    """Change user password"""
    try:
        data = request.get_json()
        current_password = data.get('current_password')
        new_password = data.get('new_password')
        
        if not current_password or not new_password:
            return jsonify({'error': 'Current and new password required'}), 400
        
        # Verify current password
        if not current_user.check_password(current_password):
            return jsonify({'error': 'Current password is incorrect'}), 401
        
        # Validate new password
        if len(new_password) < 8:
            return jsonify({'error': 'New password must be at least 8 characters'}), 400
        
        # Update password
        current_user.set_password(new_password)
        db.session.commit()
        
        return jsonify({'success': True, 'message': 'Password updated'}), 200
    
    except Exception as e:
        db.session.rollback()
        return jsonify({'error': 'Failed to change password'}), 500


@auth_bp.route('/api/user/data-export', methods=['GET'])
@login_required
def data_export():
    """GDPR data export — returns all user data as JSON download. Rate limited to 1/hour."""
    from app import check_rate_limit
    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '127.0.0.1').split(',')[0].strip()
    allowed, _ = check_rate_limit(f'user:{current_user.id}', 'data_export', max_hits=1, window_seconds=3600)
    if not allowed:
        return jsonify({'error': 'Data export is limited to once per hour. Please try again later.'}), 429

    try:
        from models import (CandidateNote, TextHighlight, ForumMessage, RevisionSession,
                            UserQAProgress, LearningQuestionProgress, RadIQQuery,
                            ContentRequest, CaseFlag, StudyProgress)

        user = current_user
        export = {
            'export_date': datetime.utcnow().isoformat(),
            'profile': {
                'id': user.id,
                'email': user.email,
                'full_name': user.full_name,
                'display_name': user.display_name,
                'role': user.role.value if user.role else None,
                'created_at': user.created_at.isoformat() if user.created_at else None,
                'last_login': user.last_login.isoformat() if user.last_login else None,
                'subscription_status': user.subscription_status.value if user.subscription_status else None,
                'totp_enabled': user.totp_enabled if hasattr(user, 'totp_enabled') else False,
            },
            'notes': [
                {'case_id': n.case_id, 'content': n.content, 'created_at': n.created_at.isoformat() if n.created_at else None}
                for n in CandidateNote.query.filter_by(user_id=user.id).all()
            ],
            'highlights': [
                {'case_id': h.case_id, 'text': h.highlighted_text, 'created_at': h.created_at.isoformat() if h.created_at else None}
                for h in TextHighlight.query.filter_by(user_id=user.id).all()
            ],
            'forum_posts': [
                {'id': m.id, 'content': m.content, 'created_at': m.created_at.isoformat() if m.created_at else None}
                for m in ForumMessage.query.filter_by(user_id=user.id).all()
            ],
            'study_sessions': [
                {'id': s.id, 'started_at': s.started_at.isoformat() if s.started_at else None,
                 'ended_at': s.ended_at.isoformat() if s.ended_at else None,
                 'cases_viewed': s.cases_viewed if hasattr(s, 'cases_viewed') else None}
                for s in RevisionSession.query.filter_by(user_id=user.id).all()
            ],
            'content_requests': [
                {'id': cr.id, 'title': cr.title, 'description': cr.description,
                 'status': cr.status, 'created_at': cr.created_at.isoformat() if cr.created_at else None}
                for cr in ContentRequest.query.filter_by(user_id=user.id).all()
            ],
            'flagged_cases': [
                {'case_id': f.case_id, 'created_at': f.created_at.isoformat() if f.created_at else None}
                for f in CaseFlag.query.filter_by(user_id=user.id).all()
            ],
        }

        # Optional tables — some may not exist for all users
        try:
            export['qa_progress'] = [
                {'question_id': q.question_id, 'is_correct': q.is_correct,
                 'attempted_at': q.attempted_at.isoformat() if q.attempted_at else None}
                for q in UserQAProgress.query.filter_by(user_id=user.id).all()
            ]
        except Exception:
            export['qa_progress'] = []

        try:
            export['learning_progress'] = [
                {'question_id': lp.question_id, 'is_correct': lp.is_correct,
                 'attempted_at': lp.attempted_at.isoformat() if lp.attempted_at else None}
                for lp in LearningQuestionProgress.query.filter_by(user_id=user.id).all()
            ]
        except Exception:
            export['learning_progress'] = []

        try:
            export['radiq_queries'] = [
                {'agent_type': rq.agent_type, 'query_text': rq.query_text,
                 'created_at': rq.created_at.isoformat() if rq.created_at else None}
                for rq in RadIQQuery.query.filter_by(user_id=user.id).all()
            ]
        except Exception:
            export['radiq_queries'] = []

        import json as _json
        response = current_app.response_class(
            response=_json.dumps(export, indent=2, default=str),
            status=200,
            mimetype='application/json'
        )
        response.headers['Content-Disposition'] = f'attachment; filename="radinsights-data-export-{user.id}.json"'
        return response

    except Exception as e:
        logger.error(f"Data export error for user {current_user.id}: {e}")
        return jsonify({'error': 'Failed to export data. Please try again.'}), 500