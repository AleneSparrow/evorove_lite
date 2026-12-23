import hashlib
import hmac
import ipaddress
import os
from pathlib import Path
from urllib.parse import urlparse
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from uuid import uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, InvalidHashError
from fastapi import HTTPException
from itsdangerous import URLSafeTimedSerializer, BadSignature

from .db import connect, now

HASHER = PasswordHasher()
COOKIE = "evorove_session"
LEGACY_PBKDF2_PREFIX = "pbkdf2_sha256"


def client_ip(request):
    peer = request.client.host if request.client else "unknown"
    if peer in {"127.0.0.1", "::1"}:
        forwarded = request.headers.get("cf-connecting-ip", "")
        try:
            return str(ipaddress.ip_address(forwarded))
        except ValueError:
            pass
    return peer


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def email_address(value):
    value = value.strip().lower()
    if len(value) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise HTTPException(400, "Enter a valid email address")
    return value


def password_rule(password):
    if not 12 <= len(password) <= 1024:
        raise HTTPException(400, "Password must contain 12–1024 characters")


def verify_legacy_password(password, stored):
    """Verify the one PBKDF2 format emitted by the retired application."""
    try:
        label, iterations_text, salt_hex, expected_hex = stored.split("$")
        if label != LEGACY_PBKDF2_PREFIX:
            return False
        iterations = int(iterations_text)
        if not 100_000 <= iterations <= 2_000_000:
            return False
        salt = bytes.fromhex(salt_hex)
        expected = bytes.fromhex(expected_hex)
        if not 8 <= len(salt) <= 64 or len(expected) != hashlib.sha256().digest_size:
            return False
    except (AttributeError, TypeError, ValueError):
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(candidate, expected)


RATE_LIMIT_CAPS = (30, 8)  # per ip, per email


def rate_limit_keys(ip, email, kind):
    return [digest(f"{kind}:ip:{ip}"), digest(f"{kind}:email:{email}")]


def rate_limit(settings, ip, email, kind):
    """Count this attempt, win or lose, and block once the window's cap is exceeded.
    Used by signup and password reset, where every request -- not just a failure --
    is itself the thing worth limiting."""
    stamp = int(time.time())
    limited = False
    with connect(settings.db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM rate_limits WHERE window_start < ?", (stamp - 900,))
        for key, cap in zip(rate_limit_keys(ip, email, kind), RATE_LIMIT_CAPS):
            db.execute("INSERT INTO rate_limits VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET attempts=attempts+1", (key, stamp))
            limited |= db.execute("SELECT attempts FROM rate_limits WHERE key=?", (key,)).fetchone()[0] > cap
    if limited:
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes")


def login_rate_limit_exceeded(settings, ip, email):
    """Read-only: has this ip/email already exceeded the login window's cap? Checked
    before spending Argon2 work on a password that may turn out to be correct."""
    stamp = int(time.time())
    with connect(settings.db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM rate_limits WHERE window_start < ?", (stamp - 900,))
        rows = [db.execute("SELECT attempts FROM rate_limits WHERE key=?", (key,)).fetchone()
                for key in rate_limit_keys(ip, email, "login")]
    return any(row and row[0] > cap for row, cap in zip(rows, RATE_LIMIT_CAPS))


def record_login_failure(settings, ip, email):
    """A login counts against the window only once it is known to have failed, so a
    legitimate owner logging in often and correctly is never the one who gets locked
    out."""
    stamp = int(time.time())
    with connect(settings.db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        for key in rate_limit_keys(ip, email, "login"):
            db.execute("INSERT INTO rate_limits VALUES (?,1,?) ON CONFLICT(key) DO UPDATE SET attempts=attempts+1", (key, stamp))


# Stored only for accounts that have never set a password. login() rejects it.
OAUTH_ONLY_PASSWORD = "oauth-only"
SIGN_IN_LABELS = {"password": "Email and password", "google": "Google", "microsoft": "Microsoft"}


def has_password(user):
    stored = user["password_hash"] if user else ""
    return stored.startswith("$argon2") or stored.startswith(LEGACY_PBKDF2_PREFIX + "$")


def business_name_or_reject(name):
    if not name.strip() or len(name) > 200:
        raise HTTPException(400, "Enter a business name (up to 200 characters)")
    return name.strip()


def profile_business_name(name, email):
    cleaned = " ".join(name.split()) if isinstance(name, str) else ""
    if not cleaned:
        cleaned = email.split("@", 1)[0]
    cleaned = cleaned[:200].strip()
    return cleaned or "My business"


def insert_owner(db, email, password_hash, name):
    from .billing import trial_ends_at_from
    business, user = str(uuid4()), str(uuid4())
    created = now()
    db.execute("INSERT INTO businesses(id,name,created_at,plan,trial_ends_at) VALUES (?,?,?,?,?)",
               (business, name, created, "trial", trial_ends_at_from(created)))
    db.execute("INSERT INTO users(id,email,password_hash,business_id,role,created_at) VALUES (?,?,?,?,?,?)",
               (user, email, password_hash, business, "owner", created))
    return user


def signup(settings, email, password, name):
    email = email_address(email)
    password_rule(password)
    name = business_name_or_reject(name)
    password_hash = HASHER.hash(password)
    try:
        with connect(settings.db_path) as db:
            return insert_owner(db, email, password_hash, name)
    except sqlite3.IntegrityError:
        raise HTTPException(400, "Unable to create account with these details") from None


def complete_social_login(settings, provider, subject, email, name):
    """Enter the account that already uses this verified email, or open a new one.

    The provider subject stays attached to the first account that claimed it.
    A second subject for the same provider is refused, so two Google accounts
    cannot be swapped onto one email.
    """
    if provider not in {"google", "microsoft"}:
        raise HTTPException(400, "Sign-in did not complete. Try again.")
    email = email_address(email)
    subject = subject.strip() if isinstance(subject, str) else ""
    if not subject or len(subject) > 256 or any(ord(char) < 32 for char in subject):
        raise HTTPException(400, "Sign-in did not complete. Try again.")
    name = profile_business_name(name, email)
    try:
        return _complete_social_login(settings, provider, subject, email, name)
    except sqlite3.IntegrityError:
        return _complete_social_login(settings, provider, subject, email, name)


def _complete_social_login(settings, provider, subject, email, name):
    with connect(settings.db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        identity = db.execute(
            "SELECT user_id FROM auth_identities WHERE provider=? AND subject=?",
            (provider, subject)).fetchone()
        if identity:
            db.execute(
                "UPDATE auth_identities SET email=? WHERE provider=? AND subject=?",
                (email, provider, subject))
            return identity["user_id"]
        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if user:
            if user["role"] != "owner":
                raise HTTPException(403, "Owner access required")
            other = db.execute(
                "SELECT subject FROM auth_identities WHERE user_id=? AND provider=?",
                (user["id"], provider)).fetchone()
            if other and other["subject"] != subject:
                raise HTTPException(409, "This email is already linked to a different account")
            if not other:
                db.execute(
                    "INSERT INTO auth_identities(user_id,provider,subject,email,created_at) VALUES (?,?,?,?,?)",
                    (user["id"], provider, subject, email, now()))
            return user["id"]
        user_id = insert_owner(db, email, OAUTH_ONLY_PASSWORD, name)
        db.execute(
            "INSERT INTO auth_identities(user_id,provider,subject,email,created_at) VALUES (?,?,?,?,?)",
            (user_id, provider, subject, email, now()))
        return user_id


def sign_in_methods(settings, user_id):
    with connect(settings.db_path) as db:
        user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        rows = db.execute(
            "SELECT provider, email FROM auth_identities WHERE user_id=? ORDER BY provider",
            (user_id,)).fetchall()
    methods = []
    password = bool(user and has_password(user))
    if password:
        methods.append({
            "provider": "password", "label": SIGN_IN_LABELS["password"],
            "email": user["email"], "removable": False})
    total = len(rows) + (1 if password else 0)
    for row in rows:
        methods.append({
            "provider": row["provider"], "label": SIGN_IN_LABELS.get(row["provider"], row["provider"]),
            "email": row["email"], "removable": total > 1})
    return methods


def unlink_identity(settings, user_id, provider):
    if provider not in {"google", "microsoft"}:
        raise HTTPException(404, "Unknown sign-in method")
    with connect(settings.db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        user = db.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            raise HTTPException(404, "Unknown sign-in method")
        rows = db.execute("SELECT provider FROM auth_identities WHERE user_id=?", (user_id,)).fetchall()
        linked = {row["provider"] for row in rows}
        if provider not in linked:
            raise HTTPException(404, "That sign-in method is not linked")
        if len(linked) - 1 + (1 if has_password(user) else 0) < 1:
            raise HTTPException(403, "Keep at least one way to sign in")
        db.execute("DELETE FROM auth_identities WHERE user_id=? AND provider=?", (user_id, provider))


def login(settings, email, password, ip):
    email = email_address(email)
    if login_rate_limit_exceeded(settings, ip, email):
        raise HTTPException(429, "Too many attempts. Try again in 15 minutes")
    with connect(settings.db_path) as db:
        user = db.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        if not user:
            # A confirmed second sign-in address (Account > Sign-in > Add another
            # email) logs in to the same account as the primary address.
            secondary = db.execute("SELECT user_id FROM user_emails WHERE email=?", (email,)).fetchone()
            if secondary:
                user = db.execute("SELECT * FROM users WHERE id=?", (secondary["user_id"],)).fetchone()
    # Equal Argon2 work for an unknown email; never reveal whether an account exists.
    stored = user["password_hash"] if user else HASHER.hash(secrets.token_urlsafe(24))
    legacy = stored.startswith(LEGACY_PBKDF2_PREFIX + "$")
    if legacy:
        valid = verify_legacy_password(password, stored)
    else:
        try:
            valid = HASHER.verify(stored, password)
        except (VerificationError, InvalidHashError):
            valid = False
    if not user or not valid:
        record_login_failure(settings, ip, email)
        raise HTTPException(401, "Invalid email or password")
    if legacy:
        upgraded = HASHER.hash(password)
        with connect(settings.db_path) as db:
            db.execute(
                "UPDATE users SET password_hash=? WHERE id=? AND password_hash=?",
                (upgraded, user["id"], stored),
            )
    return user["id"]


def serializer(settings):
    return URLSafeTimedSerializer(settings.secret, salt="session")


def start_session(settings, user_id, response):
    token = secrets.token_urlsafe(32)
    with connect(settings.db_path) as db:
        db.execute("DELETE FROM sessions WHERE expires_at<=?", (now(),))
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), user_id, (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()))
    response.set_cookie(COOKIE, serializer(settings).dumps(token), max_age=604800, httponly=True, secure=True, samesite="lax")


def session_hash(settings, request):
    try:
        return digest(serializer(settings).loads(request.cookies.get(COOKIE, ""), max_age=604800))
    except BadSignature:
        return ""


def current_user(settings, request):
    with connect(settings.db_path) as db:
        user = db.execute("SELECT users.* FROM users JOIN sessions ON users.id=sessions.user_id WHERE sessions.token_hash=? AND sessions.expires_at>?", (session_hash(settings, request), now())).fetchone()
    if not user:
        raise HTTPException(303, headers={"Location": "/login"})
    if user["role"] != "owner":
        raise HTTPException(403, "Owner access required")
    return dict(user)


def send_reset(settings, recipient, token):
    host = settings.get("SYSTEM_SMTP_HOST")
    message = EmailMessage()
    message["From"] = settings.get("SYSTEM_SMTP_FROM", "dev@localhost")
    message["To"] = recipient
    message["Subject"] = "Reset your Evorove password"
    message.set_content(f"Reset your password within 30 minutes:\n{settings.base_url}/reset?token={token}\n")
    if not host:
        if urlparse(settings.base_url).hostname not in {"localhost", "127.0.0.1"}:
            raise RuntimeError("System SMTP is not configured")
        mailbox = Path(".local/mailbox")
        mailbox.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = mailbox / (str(uuid4()) + ".eml")
        with open(path, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as file:
            file.write(message.as_string())
        return
    with smtplib.SMTP(host, int(settings.get("SYSTEM_SMTP_PORT", "587")), timeout=15) as smtp:
        smtp.starttls(context=ssl.create_default_context())
        if settings.get("SYSTEM_SMTP_USER"):
            smtp.login(settings.get("SYSTEM_SMTP_USER"), settings.get("SYSTEM_SMTP_PASSWORD"))
        smtp.send_message(message)


def request_reset(settings, email, ip):
    email = email_address(email)
    rate_limit(settings, ip, email, "reset")
    token = secrets.token_urlsafe(32)
    with connect(settings.db_path) as db:
        user = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
        if user:
            db.execute("INSERT INTO password_resets VALUES (?,?,?,0)", (digest(token), user[0], (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()))
    if user:
        try:
            send_reset(settings, email, token)
        except Exception:
            with connect(settings.db_path) as db:
                db.execute("UPDATE password_resets SET used=1 WHERE token_hash=?", (digest(token),))
                db.execute("INSERT INTO log(event,detail,created_at) VALUES ('reset_mail_failed','System SMTP delivery failed',?)", (now(),))


def reset_password(settings, token, password):
    password_rule(password)
    hashed = HASHER.hash(password)
    with connect(settings.db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        reset = db.execute("SELECT * FROM password_resets WHERE token_hash=? AND used=0 AND expires_at>?", (digest(token), now())).fetchone()
        if not reset:
            raise HTTPException(400, "Invalid or expired reset link")
        db.execute("UPDATE users SET password_hash=? WHERE id=?", (hashed, reset["user_id"]))
        db.execute("UPDATE password_resets SET used=1 WHERE user_id=?", (reset["user_id"],))
        db.execute("DELETE FROM sessions WHERE user_id=?", (reset["user_id"],))
