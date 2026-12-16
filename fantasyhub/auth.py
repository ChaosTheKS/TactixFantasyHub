"""Authentication, roles, permissions and CSRF protection."""
import functools
import hmac
import secrets
import time

from flask import abort, g, jsonify, redirect, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from . import db

# Pages a limited admin can be granted. 'admins' (managing admins) is primary-only.
ADMIN_PERMS = {
    "games": "Games and rules",
    "athletes": "Athlete pool",
    "data": "Data import and predictions",
    "tiers": "Subscription tiers",
    "users": "User management and payment errors",
    "audit": "Audit log",
}

_attempts = {}  # (ip, email) -> [timestamps]; in-memory, per process


def hash_password(pw):
    return generate_password_hash(pw)


def verify_password(pw_hash, pw):
    return check_password_hash(pw_hash, pw)


def password_problem(pw):
    if len(pw or "") < 8:
        return "Password must be at least 8 characters."
    if pw.lower() == pw or pw.upper() == pw or not any(c.isdigit() for c in pw):
        return "Use upper and lower case letters and at least one number."
    return None


def throttled(ip, email, limit=8, window=600):
    now = time.time()
    key = (ip, email.lower())
    lst = [t for t in _attempts.get(key, []) if now - t < window]
    _attempts[key] = lst
    return len(lst) >= limit


def note_failed_login(ip, email):
    _attempts.setdefault((ip, email.lower()), []).append(time.time())


def clear_failed_logins(ip, email):
    _attempts.pop((ip, email.lower()), None)


def load_user():
    uid = session.get("uid")
    g.user = None
    if uid:
        u = db.q1(db.get_db(), "SELECT * FROM users WHERE id=? AND active=1", (uid,))
        if u:
            g.user = u
        else:
            session.clear()


def user_perms(u):
    if not u or u["role"] != "admin":
        return set()
    if u["is_primary"]:
        return set(ADMIN_PERMS) | {"admins"}
    return set(db.jl(u["perms"], []) or []) & set(ADMIN_PERMS)


def login_required(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        if not g.user:
            if request.path.startswith("/api/"):
                return jsonify({"error": "Please log in."}), 401
            return redirect(url_for("site.login", next=request.path))
        return fn(*a, **kw)
    return wrapper


def admin_required(perm=None):
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            if not g.user:
                return redirect(url_for("site.login", next=request.path))
            if g.user["role"] != "admin":
                abort(403)
            if perm and perm not in user_perms(g.user):
                abort(403)
            return fn(*a, **kw)
        return wrapper
    return deco


# --- CSRF -----------------------------------------------------------------------

def csrf_token():
    tok = session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        session["csrf"] = tok
    return tok


def check_csrf():
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    if request.endpoint and request.endpoint.startswith("site.webhook_"):
        return None  # signed by the payment provider instead
    sent = request.headers.get("X-CSRF-Token") or request.form.get("_csrf") or ""
    want = session.get("csrf", "")
    if not want or not hmac.compare_digest(sent, want):
        abort(400, "Your session expired or the form was tampered with. Reload the page and try again.")
    return None
