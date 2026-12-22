import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, quote, urlparse

from fastapi import FastAPI, Request, HTTPException
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer, BadSignature
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import account, auth, billing, board, business_setup, calendar, catalog, chat, collect, contacts, facts, gmail, keys, messages_view, naics, outlook, outreach, parser, search, sms, social, widget
from .scheduler import Scheduler
from .db import ROOT, connect, migrate, now
from .settings import load

log = logging.getLogger(__name__)


def log_redacted(message, exc):
    """Keep the stack location in the process log, but an exception's own
    message may carry provider data or secrets, so never pass it through."""
    safe_error = RuntimeError("Exception details redacted")
    log.error(message, type(exc).__name__, exc_info=(RuntimeError, safe_error, exc.__traceback__))


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "same-origin",
    "Strict-Transport-Security": "max-age=31536000",
    "Permissions-Policy": "geolocation=(), microphone=(), camera=(), payment=(), usb=()",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'",
}


def static_cache_control(path):
    """no-store stays the rule for HTML/API; a cacheable path (favicon, a
    static asset) gets a real Cache-Control instead, so fonts and CSS are
    not re-downloaded on every page load."""
    if path == "/favicon.ico":
        return "public, max-age=604800"
    if path == "/widget.js" or path == "/static/widget.css":
        return "public, max-age=3600"
    if not path.startswith("/static/"):
        return "no-store"
    if path == "/static/style.css":
        return "public, max-age=3600"
    return "public, max-age=31536000, immutable"


def canonical_host(settings):
    return urlparse(settings.base_url).hostname


def allowed_origins(settings):
    extra = {origin.strip().rstrip("/") for origin in settings.get("EXTRA_ALLOWED_ORIGINS", "").split(",") if origin.strip()}
    return {settings.base_url, *extra}


def without_reraise(asgi_app):
    """Starlette's ServerErrorMiddleware re-raises every unhandled exception after
    sending the response our own exception_handler(Exception) already built, purely
    so the ASGI server can log it -- which would print the exception's own,
    unredacted message straight to the process log. That handler already wrote a
    safe, redacted line and the response is already sent by the time this re-raise
    happens, so drop it here, outside everything Starlette controls."""
    async def wrapped(scope, receive, send):
        try:
            await asgi_app(scope, receive, send)
        except Exception:
            if scope["type"] != "http":
                raise
    return wrapped


def create_app(settings=None, *, scheduler_enabled=True):
    @asynccontextmanager
    async def lifespan(app):
        app.state.settings = settings or load()
        migrate(app.state.settings.db_path)
        app.state.scheduler = Scheduler(app.state.settings)
        app.state.search_previews = {}
        app.state.search_preview_tasks = set()
        if scheduler_enabled:
            app.state.scheduler.start()
        try:
            yield
        finally:
            await app.state.scheduler.stop()
            if app.state.search_preview_tasks:
                await asyncio.gather(*app.state.search_preview_tasks, return_exceptions=True)

    app = FastAPI(lifespan=lifespan)
    templates = Jinja2Templates(directory=str(ROOT / "app/templates"))
    templates.env.filters["relative_time"] = board.relative_time
    templates.env.filters["funnel_summary"] = board.funnel_summary
    app.mount("/static", StaticFiles(directory=ROOT / "app/static"), name="static")

    def apply_security_headers(response, cache_control="no-store"):
        response.headers.update({**SECURITY_HEADERS, "Cache-Control": cache_control})
        return response

    def error_page(request, status):
        # htmx swaps the response into a board pane, so it gets the panel only.
        template = "error_fragment.html" if request.headers.get("hx-request") == "true" else f"{status}.html"
        response = templates.TemplateResponse(request=request, name=template, context={"code": status}, status_code=status)
        return apply_security_headers(response)

    def parser_error(status, detail):
        return apply_security_headers(JSONResponse({"detail": detail}, status_code=status))

    @app.exception_handler(StarletteHTTPException)
    async def http_errors(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/internal/parser"):
            return parser_error(exc.status_code, exc.detail)
        if exc.status_code == 404:
            return error_page(request, 404)
        if exc.status_code == 500:
            return error_page(request, 500)
        response = await http_exception_handler(request, exc)
        return apply_security_headers(response)

    @app.exception_handler(Exception)
    async def unhandled_error(request: Request, exc: Exception):
        log_redacted("Unhandled %s", exc)
        if request.url.path.startswith("/internal/parser"):
            return parser_error(500, "Parser ingest failed")
        return error_page(request, 500)

    @app.middleware("http")
    async def security_headers(request, call_next):
        settings_ = request.app.state.settings
        host = canonical_host(settings_)
        if host and request.url.hostname == "www." + host:
            target = settings_.base_url + request.url.path
            if request.url.query:
                target += "?" + request.url.query
            return apply_security_headers(RedirectResponse(target, status_code=301))
        return apply_security_headers(await call_next(request), static_cache_control(request.url.path))

    def render(request, template, **context):
        s = request.app.state.settings
        nonce = request.cookies.get("csrf") or secrets.token_urlsafe(24)
        csrf = URLSafeTimedSerializer(s.secret, salt="csrf").dumps(nonce)
        response = templates.TemplateResponse(request=request, name=template, context={
            "csrf": csrf, **billing.payment_links(s), **context,
            "operator_name": s.operator_name, "operator_address": s.operator_address})
        response.set_cookie("csrf", nonce, secure=True, httponly=True, samesite="lax", max_age=3600)
        return response

    async def form(request, *, upload=False):
        content_type = request.headers.get('content-type', '')
        multipart = upload and content_type.split(';')[0] == 'multipart/form-data'
        if not multipart and content_type.split(';')[0] != 'application/x-www-form-urlencoded':
            raise HTTPException(415, 'Use a form or CSV upload')
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > (5_000_000 if upload else 16384):
                raise HTTPException(413, 'Form is too large')
        fields = contacts.multipart_fields(content_type, bytes(body)) if multipart else {
            key: values[0] for key, values in parse_qs(body.decode(), keep_blank_values=True).items()}
        _verify_csrf_and_origin(request, fields.get("csrf", ""))
        return fields

    def _verify_csrf_and_origin(request, csrf_token):
        try:
            nonce = URLSafeTimedSerializer(request.app.state.settings.secret, salt="csrf").loads(csrf_token, max_age=3600)
            if not secrets.compare_digest(nonce, request.cookies.get("csrf", "")):
                raise BadSignature("CSRF")
        except BadSignature:
            raise HTTPException(403, "Reload the page and try again") from None
        origin = request.headers.get("origin")
        if origin == "null" or (origin and origin.rstrip("/") not in allowed_origins(request.app.state.settings)):
            raise HTTPException(403, "Invalid origin")

    async def materials_form(request):
        # A materials upload can be a PDF, spreadsheet or image: handled by
        # facts.parse_multipart, which keeps every part's raw bytes instead
        # of force-decoding as text.
        content_type = request.headers.get('content-type', '')
        if content_type.split(';')[0] != 'multipart/form-data':
            raise HTTPException(415, 'Use a file upload form')
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > facts.MAX_SIZE + 65536:
                raise HTTPException(413, 'File is too large')
        parts = facts.parse_multipart(content_type, bytes(body))
        try:
            csrf_token = parts.get('csrf', {}).get('data', b'').decode()
        except UnicodeDecodeError:
            csrf_token = ''
        _verify_csrf_and_origin(request, csrf_token)
        return parts

    @app.get("/favicon.ico")
    def favicon():
        # Browsers and bots request this at the root regardless of any <link>.
        return FileResponse(ROOT / "app/static/favicon.ico", media_type="image/x-icon")

    @app.get("/health")
    def health(request: Request):
        with connect(request.app.state.settings.db_path) as db:
            db.execute("SELECT 1").fetchone()
            rows = {row['kind']: row['last_success_at'] for row in db.execute(
                "SELECT kind,max(finished_at) AS last_success_at FROM runs "
                "WHERE status='ok' GROUP BY kind")}
        scheduler = {kind: {'last_success_at': rows.get(kind)}
                     for kind in ('search', 'send', 'poll', 'follow_up')}
        last_search = rows.get('search')
        stale = True
        if last_search:
            try:
                stamp = datetime.fromisoformat(last_search.replace('Z', '+00:00'))
                if stamp.tzinfo is not None:
                    stale = datetime.now(timezone.utc) - stamp.astimezone(timezone.utc) > timedelta(hours=26)
            except (TypeError, ValueError):
                pass
        return {"status": "ok", "scheduler": scheduler, "stale": stale}

    @app.get("/")
    def home(request: Request):
        return render(request, "landing.html")

    @app.get("/signup")
    @app.get("/login")
    @app.get("/forgot-password")
    @app.get("/reset")
    def auth_page(request: Request):
        mode = request.url.path.strip("/")
        code = request.query_params.get("error", "")
        return render(request, "auth.html", mode=mode, token=request.query_params.get("token", ""),
                      providers=social.configured(request.app.state.settings) if mode in {"login", "signup"} else [],
                      error=social.ERROR_TEXT.get(code, ""))

    @app.post("/signup")
    async def signup(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        await run_in_threadpool(auth.rate_limit, s, auth.client_ip(request), fields.get("email", "").lower(), "signup")
        user_id = await run_in_threadpool(auth.signup, s, fields.get("email", ""), fields.get("password", ""), fields.get("business_name", ""))
        response = RedirectResponse("/app", status_code=303)
        auth.start_session(s, user_id, response)
        return response

    def _twofa_serializer(s):
        return URLSafeTimedSerializer(s.secret, salt="login-2fa")

    @app.post("/login")
    async def login(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        password = fields.get("password", "")
        if len(password) > 1024:
            raise HTTPException(400, "Password is too long")
        user_id = await run_in_threadpool(auth.login, s, fields.get("email", ""), password, auth.client_ip(request))

        def challenge_or_none():
            with connect(s.db_path) as db:
                user_row = db.execute('SELECT phone, twofa_enabled FROM users WHERE id=?', (user_id,)).fetchone()
                if not user_row or not user_row['twofa_enabled']:
                    return None
                device_token = request.cookies.get(sms.DEVICE_COOKIE, '')
                if sms.is_trusted_device(db, user_id, device_token):
                    return None
                code_id, code = sms.issue_code(db, user_id, user_row['phone'], 'login')
            return code_id, code, user_row['phone']

        challenge = await run_in_threadpool(challenge_or_none)
        if challenge:
            code_id, code, phone = challenge
            twilio = sms.provider(s)
            if twilio:
                await run_in_threadpool(twilio.send_code, phone, code)
            token = _twofa_serializer(s).dumps({'u': user_id, 'c': code_id})
            return RedirectResponse(f'/login/2fa?token={token}', status_code=303)
        response = RedirectResponse("/app", status_code=303)
        auth.start_session(s, user_id, response)
        return response

    @app.get('/login/2fa')
    def login_2fa_page(request: Request):
        return render(request, 'two_step.html', token=request.query_params.get('token', ''),
                      error=request.query_params.get('error') == '1')

    @app.post('/login/2fa')
    async def login_2fa_verify(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        token = fields.get('token', '')
        try:
            payload = _twofa_serializer(s).loads(token, max_age=600)
        except BadSignature:
            raise HTTPException(400, 'That link expired. Log in again.') from None
        user_id, code_id = payload.get('u'), payload.get('c')

        def verify():
            with connect(s.db_path) as db:
                return sms.verify_code(db, code_id, user_id, fields.get('code', ''))

        if not await run_in_threadpool(verify):
            return RedirectResponse(f'/login/2fa?token={token}&error=1', status_code=303)
        response = RedirectResponse("/app", status_code=303)
        auth.start_session(s, user_id, response)
        device_token = request.cookies.get(sms.DEVICE_COOKIE) or secrets.token_urlsafe(32)
        with connect(s.db_path) as db:
            sms.trust_device(db, user_id, device_token)
        response.set_cookie(sms.DEVICE_COOKIE, device_token, max_age=sms.DEVICE_MAX_AGE,
                             httponly=True, secure=True, samesite="lax")
        return response

    @app.get("/auth/{provider}/start")
    def social_start(request: Request, provider: str):
        if provider not in social.PROVIDERS:
            raise HTTPException(404, "That sign-in method is not available")
        s = request.app.state.settings
        auth.rate_limit(s, auth.client_ip(request), secrets.token_hex(16), "oauth")
        url, cookie = social.begin(s, provider, "signup" if request.query_params.get("from") == "signup" else "login")
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(social.COOKIE, cookie, max_age=600, httponly=True, secure=True, samesite="lax")
        return response

    @app.get("/auth/{provider}/callback")
    def social_callback(request: Request, provider: str):
        if provider not in social.PROVIDERS:
            raise HTTPException(404, "That sign-in method is not available")
        s = request.app.state.settings
        cookie = request.cookies.get(social.COOKIE, "")
        page = social.return_page(s, cookie)

        def back(code):
            response = RedirectResponse(f"/{page}?error={code}", status_code=303)
            response.delete_cookie(social.COOKIE, secure=True, httponly=True, samesite="lax")
            return response

        if request.query_params.get("error"):
            return back("denied")
        auth.rate_limit(s, auth.client_ip(request), secrets.token_hex(16), "oauth")
        try:
            user_id = social.finish(s, provider, request.query_params.get("code", ""), request.query_params.get("state", ""), cookie)
        except social.SocialLoginError as exc:
            return back(exc.code if exc.code in social.ERROR_TEXT else "failed")
        response = RedirectResponse("/app", status_code=303)
        auth.start_session(s, user_id, response)
        response.delete_cookie(social.COOKIE, secure=True, httponly=True, samesite="lax")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        await form(request)
        s = request.app.state.settings
        with connect(s.db_path) as db:
            db.execute("DELETE FROM sessions WHERE token_hash=?", (auth.session_hash(s, request),))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(auth.COOKIE, secure=True, httponly=True, samesite="lax")
        return response

    @app.post("/forgot-password")
    async def forgot(request: Request):
        fields = await form(request)
        await run_in_threadpool(auth.request_reset, request.app.state.settings, fields.get("email", ""), auth.client_ip(request))
        return render(request, "notice.html", message="If an account exists, a reset email has been sent.")

    @app.post("/reset")
    async def reset(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        auth.rate_limit(s, auth.client_ip(request), auth.digest(fields.get("token", "")), "reset-token")
        await run_in_threadpool(auth.reset_password, s, fields.get("token", ""), fields.get("password", ""))
        return RedirectResponse("/login", status_code=303)

    @app.get('/account')
    def account_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        business = board.business(s, bid)
        pending_code = request.query_params.get('2fa_code') if request.query_params.get('2fa') == 'pending' else None
        return render(request, 'account.html', **board.sidebar(s, bid, user),
                      me=user, has_photo=bool(user.get('photo_path')),
                      plan_label='TRIAL' if billing.is_on_trial(business) else (business.get('plan') or 'starter').upper(),
                      has_password=auth.has_password(user),
                      oauth_label=next((m['label'] for m in auth.sign_in_methods(s, user['id']) if m['provider'] != 'password'), 'Google'),
                      sign_in_methods=auth.sign_in_methods(s, user['id']),
                      secondary_emails=account.secondary_emails(s, user['id']),
                      twofa_available=sms.configured(s), twofa_pending_code=pending_code,
                      twofa_error=request.query_params.get('2fa_error') == '1')

    @app.post('/account/profile')
    async def account_profile(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(account.update_profile, s, user['id'], fields.get('display_name', ''), fields.get('timezone', ''))
        return RedirectResponse('/account?saved=1', status_code=303)

    @app.post('/account/photo')
    async def account_photo(request: Request):
        parts = await materials_form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        photo = parts.get('photo')
        if not photo:
            raise HTTPException(400, 'Choose a photo')
        await run_in_threadpool(account.save_photo, s, user['id'], photo.get('content_type', ''), photo.get('data', b''))
        return RedirectResponse('/account?photo=saved', status_code=303)

    @app.get('/account/photo')
    def account_photo_get(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if not user.get('photo_path'):
            raise HTTPException(404, 'No photo')
        return FileResponse(user['photo_path'], media_type='image/jpeg')

    @app.post('/account/password')
    async def account_password(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if auth.has_password(user):
            await run_in_threadpool(account.change_password, s, user, fields.get('current_password', ''), fields.get('new_password', ''))
        else:
            await run_in_threadpool(account.set_first_password, s, user, fields.get('new_password', ''))
        return RedirectResponse('/account?password=changed', status_code=303)

    @app.post('/account/email')
    async def account_email_request(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        kind = fields.get('kind') if fields.get('kind') in {'change', 'add'} else 'add'
        auth.rate_limit(s, auth.client_ip(request), user['email'], 'account-email')
        await run_in_threadpool(account.request_email_change, s, user['id'], fields.get('email', ''), kind)
        return RedirectResponse('/account?email=sent', status_code=303)

    @app.get('/account/confirm-email')
    def account_email_confirm(request: Request):
        s = request.app.state.settings
        auth.rate_limit(s, auth.client_ip(request), auth.digest(request.query_params.get('token', '')), 'confirm-email')
        account.confirm_email_change(s, request.query_params.get('token', ''))
        return render(request, 'notice.html', message='Email confirmed. Sign in to see it on your account.')

    @app.post('/account/email/{email_id}/remove')
    async def account_email_remove(request: Request, email_id: str):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(account.remove_secondary_email, s, user['id'], email_id)
        return RedirectResponse('/account?saved=1', status_code=303)

    @app.post('/account/sign-in/{provider}/unlink')
    async def account_unlink(request: Request, provider: str):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(auth.unlink_identity, s, user['id'], provider)
        return RedirectResponse('/account?signin=removed', status_code=303)

    @app.post('/account/product-news')
    async def account_product_news(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(account.set_product_news, s, user['id'], fields.get('enabled') == '1')
        return RedirectResponse('/account?saved=1', status_code=303)

    @app.post('/account/2fa')
    async def account_2fa(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        code_id = await run_in_threadpool(account.request_2fa_enable, s, user['id'], fields.get('phone', ''))
        return RedirectResponse(f'/account?2fa=pending&2fa_code={code_id}', status_code=303)

    @app.post('/account/2fa/confirm')
    async def account_2fa_confirm(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        code_id = fields.get('code_id', '')
        ok = await run_in_threadpool(account.confirm_2fa_enable, s, user['id'], code_id, fields.get('code', ''))
        if not ok:
            return RedirectResponse(f'/account?2fa=pending&2fa_code={code_id}&2fa_error=1', status_code=303)
        return RedirectResponse('/account?2fa=enabled', status_code=303)

    @app.post('/account/2fa/disable')
    async def account_2fa_disable(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(account.disable_2fa, s, user['id'])
        return RedirectResponse('/account?saved=1', status_code=303)

    @app.post('/account/export')
    async def account_export(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        data = await run_in_threadpool(account.export_data, s, user['business_id'])
        return Response(data, media_type='application/zip',
                        headers={'Content-Disposition': 'attachment; filename="evorove-data.zip"'})

    @app.post('/account/delete')
    async def account_delete(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if fields.get('confirm', '').strip() != 'DELETE':
            raise HTTPException(400, 'Type DELETE to confirm')
        if auth.has_password(user):
            try:
                valid = auth.HASHER.verify(user['password_hash'], fields.get('password', ''))
            except Exception:
                valid = False
            if not valid:
                raise HTTPException(400, 'Incorrect password')
        await run_in_threadpool(account.delete_account, s, user['id'], user['business_id'])
        response = RedirectResponse('/login', status_code=303)
        response.delete_cookie(auth.COOKIE, secure=True, httponly=True, samesite='lax')
        return response

    @app.get("/app")
    def crm_board(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        business = board.business(s, bid)
        trial = billing.trial_view(business, s)
        return render(request, 'board.html', **board.sidebar(s, bid, user), columns=board.columns(s, bid),
                      stages=board.STAGES, kpis=board.crm_kpis(s, bid), search_text=board.search_text(business),
                      crm_subheading=board.crm_subheading(business),
                      entitled=billing.entitled(business, settings=s),
                      last=board.last_search(s, bid), can_search=billing.can_search(business, settings=s),
                      trial_days_left=trial['days_left'], trial_limit_reached=trial['limit_reached'],
                      trial_plan_starts=trial['plan_starts'], trial_search_blocked=trial['search_blocked'],
                      search_ready=bool(board.search_text(business)))

    @app.post('/app/people/{person_id}/stage')
    async def move_person_stage(request: Request, person_id: str):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(board.move_stage, s, user['business_id'], person_id, fields.get('stage', ''))
        return render(request, 'columns.html', columns=board.columns(s, user['business_id']), stages=board.STAGES)

    @app.get('/app/people/{person_id}')
    def person_detail(request: Request, person_id: str):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        return render(request, 'person.html', person=board.person(s, user['business_id'], person_id))

    @app.post('/app/people/{person_id}/payment')
    async def record_manual_payment(request: Request, person_id: str):
        fields = await form(request)
        if fields.get('confirm') != 'yes':
            raise HTTPException(400, 'Confirm that payment was received')
        s = request.app.state.settings
        user = auth.current_user(s, request)
        person = board.person(s, user['business_id'], person_id)
        if person['stage'] not in {'offer_made', 'done'}:
            raise HTTPException(409, 'Payment can only be recorded after an offer')
        if person['stage'] == 'done':
            return render(request, 'person.html', person=person)
        if person['stage'] == 'offer_made':
            try:
                await run_in_threadpool(outreach.record_payment, user['business_id'], person_id, 'manual', settings=s)
            except ValueError:
                raise HTTPException(404, 'Person not found') from None
        with connect(s.db_path) as db:
            db.execute("INSERT OR IGNORE INTO payments(id,business_id,person_id,source,event_name,test_mode,raw_event_id,created_at) VALUES (?,?,?,'manual','manual_payment',0,?,?)",
                       (str(secrets.token_urlsafe(18)), user['business_id'], person_id,
                        f"manual:{user['business_id']}:{person_id}", now()))
        return render(request, 'person.html', person=board.person(s, user['business_id'], person_id))

    @app.get('/app/conversations')
    def conversations_list(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        query = request.query_params.get('q', '')
        return render(request, 'conversations.html', **board.sidebar(s, bid, user),
                      dialogues=messages_view.dialogues(s, bid, query),
                      query=query, selected_id=None, thread_person=None, messages=[], mailbox_url=None)

    @app.get('/app/conversations/{person_id}')
    def conversations_thread(request: Request, person_id: str):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        query = request.query_params.get('q', '')
        view = messages_view.thread(s, bid, person_id)
        dialogues = messages_view.dialogues(s, bid, query)
        return render(request, 'conversations.html', **board.sidebar(s, bid, user),
                      dialogues=dialogues, query=query, selected_id=person_id,
                      thread_person=view['person'], messages=view['messages'], mailbox_url=view['mailbox_url'])

    @app.get('/app/metrics')
    def metrics_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        return render(request, 'metrics.html', **board.sidebar(s, bid, user),
                      ai_usage=keys.month_usage(s, bid), **board.metrics(s, bid))

    @app.get('/dashboard')
    def dashboard_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        period = board.parse_period(request.query_params.get('period'))
        return render(request, 'dashboard.html', **board.sidebar(s, bid, user),
                      **board.dashboard(s, bid, period))

    @app.get('/app/columns')
    def board_columns(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        return render(request, 'columns.html', columns=board.columns(s, user['business_id']), stages=board.STAGES)

    @app.get('/app/stage/{stage}')
    def stage_table_page(request: Request, stage: str):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if stage not in board.STAGE_KEYS:
            raise HTTPException(404, 'No such stage')
        params = request.query_params
        return render(request, 'stage_table.html', **board.sidebar(s, user['business_id'], user),
                      **board.people_table(
            s, user['business_id'], stage=stage, query=params.get('q', ''),
            sort=params.get('sort', 'last_action'), direction=params.get('direction', 'desc'),
            page=params.get('page', 1)))

    @app.get('/app/search-status')
    def search_status(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        return render(request, 'search_status.html', last=board.last_search(s, user['business_id']))

    @app.post('/app/find-people')
    async def find_people(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        business = board.business(s, user['business_id'])
        billing.require_search(business, settings=s)
        if billing.trial_view(business, s)['search_blocked']:
            raise HTTPException(403, billing.trial_limit_text(billing.trial_view(business, s)['plan_starts']))
        if not keys.available(s, user['business_id']):
            raise HTTPException(400, 'Add your Anthropic API key in Settings to start')
        if not board.search_text(business):
            raise HTTPException(400, 'Choose your niche and keywords in Settings first')
        request.app.state.scheduler.dispatch(user['business_id'], 'search')
        if request.headers.get('hx-request') == 'true':
            return render(request, 'search_status.html', last=board.last_search(s, user['business_id']))
        return RedirectResponse('/app', status_code=303)

    @app.get('/app/search-preview')
    def search_preview(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        billing.require_search(board.business(s, user['business_id']), settings=s)
        if not keys.available(s, user['business_id']):
            raise HTTPException(400, 'Add your Anthropic API key in Settings to start')
        return render(request, 'search_preview.html',
                      preview=request.app.state.search_previews.get(user['business_id']))

    @app.get('/app/search-preview/status')
    def search_preview_status(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        billing.require_search(board.business(s, user['business_id']), settings=s)
        if not keys.available(s, user['business_id']):
            raise HTTPException(400, 'Add your Anthropic API key in Settings to start')
        return render(request, 'search_preview_results.html',
                      preview=request.app.state.search_previews.get(user['business_id']))

    @app.post('/app/search-preview')
    async def start_search_preview(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        business = board.business(s, bid)
        billing.require_search(business, settings=s)
        if billing.trial_view(business, s)['search_blocked']:
            raise HTTPException(403, billing.trial_limit_text(billing.trial_view(business, s)['plan_starts']))
        if not keys.available(s, bid):
            raise HTTPException(400, 'Add your Anthropic API key in Settings to start')
        if not board.search_text(business):
            raise HTTPException(400, 'Choose your niche and keywords in Settings first')
        current = request.app.state.search_previews.get(bid)
        if not current or current.get('status') != 'running':
            if not billing.consume_trial_search(s, business):
                raise HTTPException(403, billing.trial_limit_text(billing.trial_view(business, s)['plan_starts']))
            request.app.state.search_previews[bid] = {'status': 'running', 'people': []}

            async def execute_preview():
                try:
                    people = await asyncio.to_thread(search.run_search, bid, limit=20, dry_run=True)
                    request.app.state.search_previews[bid] = {'status': 'ok', 'people': people}
                except Exception as exc:
                    log_redacted("Search preview failed: %s", exc)
                    request.app.state.search_previews[bid] = {'status': 'failed', 'people': []}

            task = asyncio.create_task(execute_preview())
            request.app.state.search_preview_tasks.add(task)
            task.add_done_callback(request.app.state.search_preview_tasks.discard)
        if request.headers.get('hx-request') == 'true':
            return render(request, 'search_preview_results.html',
                          preview=request.app.state.search_previews.get(bid))
        return RedirectResponse('/app/search-preview', status_code=303)

    @app.get('/app/contacts')
    def contacts_page_redirect(request: Request):
        auth.current_user(request.app.state.settings, request)
        return RedirectResponse('/app/base?add=1', status_code=303)

    def _require_contacts_access(settings_, business_id):
        business_ = board.business(settings_, business_id)
        if billing.is_client_zero(business_, settings_):
            return
        if business_['plan'] not in {'trial', 'starter', 'pro'} or not billing.entitled(business_, settings=settings_):
            raise HTTPException(403, 'An active Starter or Pro subscription is required')

    def _contacts_table(request, s, bid, user):
        params = request.query_params
        return {**board.sidebar(s, bid, user), **board.people_table(
            s, bid, query=params.get('q', ''), sort=params.get('sort', 'stage'),
            direction=params.get('direction', 'asc'), page=params.get('page', 1))}

    @app.get('/app/base')
    def base_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        return render(request, 'app_base.html', report=None, preview=None, preview_error=None,
                      columns=contacts.COLUMNS,
                      **_contacts_table(request, s, user['business_id'], user))

    @app.post('/app/base/manual')
    async def base_add_manual(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        _require_contacts_access(s, user['business_id'])
        added, reason = await run_in_threadpool(contacts.add_one, s, user['business_id'], fields)
        report = {'added': 1 if added else 0, 'skipped': 0 if added else 1,
                  'issues': [] if added else [{'row': 1, 'reason': reason}]}
        return render(request, 'app_base.html', report=report, preview=None, preview_error=None,
                      columns=contacts.COLUMNS, **_contacts_table(request, s, user['business_id'], user))

    @app.post('/app/base/csv')
    async def base_add_csv(request: Request):
        fields = await form(request, upload=True)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        _require_contacts_access(s, user['business_id'])
        rows = contacts.csv_rows(fields['csv']) if 'csv' in fields else [fields]
        report = await run_in_threadpool(contacts.add, s, user['business_id'], rows)
        return render(request, 'app_base.html', report=report, preview=None, preview_error=None,
                      columns=contacts.COLUMNS, **_contacts_table(request, s, user['business_id'], user))

    @app.post('/app/base/collect')
    async def base_collect(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        _require_contacts_access(s, user['business_id'])
        preview, preview_error = None, None
        try:
            site = collect.site_from_input(fields.get('query', ''))
        except collect.NeedsWebsite:
            preview_error = 'That looks like a personal email address. Enter the company website instead.'
        else:
            if not site:
                preview_error = 'Enter a company website or work email address.'
            else:
                preview = await run_in_threadpool(collect.collect, site)
                if preview.get('blocked'):
                    preview_error = 'This site asks automated visitors not to access it (robots.txt).'
                    preview = None
        return render(request, 'app_base.html', report=None, preview=preview, preview_error=preview_error,
                      columns=contacts.COLUMNS, **_contacts_table(request, s, user['business_id'], user))

    @app.post('/app/base/collect/confirm')
    async def base_collect_confirm(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        _require_contacts_access(s, user['business_id'])
        added, reason = await run_in_threadpool(contacts.add_one, s, user['business_id'], fields)
        report = {'added': 1 if added else 0, 'skipped': 0 if added else 1,
                  'issues': [] if added else [{'row': 1, 'reason': reason}]}
        return render(request, 'app_base.html', report=report, preview=None, preview_error=None,
                      columns=contacts.COLUMNS, **_contacts_table(request, s, user['business_id'], user))

    @app.get('/app/billing')
    def billing_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        return render(request, 'billing.html', **board.sidebar(s, user['business_id'], user))

    @app.get('/admin')
    def admin_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        billing.require_operator(s, user)
        return render(request, 'admin.html', clients=billing.list_clients(s),
                      business=board.business(s, user['business_id']))

    @app.post('/admin/{business_id}/activate/{plan}')
    async def admin_activate(request: Request, business_id: str, plan: str):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        billing.require_operator(s, user)
        await run_in_threadpool(billing.activate, s, business_id, plan, fields.get('payment_note', ''), user['id'])
        return RedirectResponse('/admin', status_code=303)

    @app.post('/admin/{business_id}/extend')
    async def admin_extend(request: Request, business_id: str):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        billing.require_operator(s, user)
        await run_in_threadpool(billing.extend, s, business_id, fields.get('payment_note', ''), user['id'])
        return RedirectResponse('/admin', status_code=303)

    ANTHROPIC_CONSOLE = {
        'console': 'https://console.anthropic.com/',
        'billing': 'https://console.anthropic.com/settings/billing',
        'keys': 'https://console.anthropic.com/settings/keys',
    }

    @app.get('/app/anthropic/{page}')
    def anthropic_console(request: Request, page: str):
        auth.current_user(request.app.state.settings, request)
        url = ANTHROPIC_CONSOLE.get(page)
        if not url:
            raise HTTPException(404, 'Unknown page')
        return RedirectResponse(url, status_code=303)

    def widget_json(request, payload, status, business):
        response = JSONResponse(payload, status_code=status)
        origin = widget.cors_origin(business, request.headers.get("origin"))
        if origin:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
            response.headers["Access-Control-Allow-Headers"] = "content-type"
        return response

    @app.get('/app/settings')
    def settings_page(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        with connect(s.db_path) as db:
            raw = calendar.load_business(db, bid)
            extra = calendar.settings_view(db, raw, s)
        del extra['business']  # board.sidebar() below supplies the same row
        key = widget.ensure_key(s, bid)
        error_code = request.query_params.get('mailbox_error')
        chosen_naics = business_setup.niche(raw['niche'])
        return render(request, 'settings.html', **extra, **board.sidebar(s, bid, user),
                      naics_code=raw['niche'] or '',
                      naics_label=chosen_naics['label'] if chosen_naics else '',
                      naics_parent=naics.parent_label(raw['niche']) if raw['niche'] else '',
                      keywords=business_setup.stored_keywords(raw),
                      keyword_limits=(business_setup.KEYWORD_MIN, business_setup.KEYWORD_MAX, business_setup.MAX_KEYWORDS),
                      lead_max=business_setup.lead_limit_max(raw, s),
                      mailbox=business_setup.mailbox_view(raw), outlook_configured=outlook.configured(s),
                      mailbox_error=business_setup.MAILBOX_MESSAGES.get(error_code or ''),
                      widget_snippet=widget.snippet(s, key),
                      materials=facts.list_materials(s, bid), company_facts=facts.list_facts(s, bid),
                      material_error=request.query_params.get('material_error'))

    @app.get('/app/settings/naics/tree')
    def naics_tree(request: Request):
        auth.current_user(request.app.state.settings, request)
        return JSONResponse(naics.tree())

    @app.get('/app/settings/naics/search')
    def naics_search(request: Request, q: str = ''):
        auth.current_user(request.app.state.settings, request)
        return JSONResponse(naics.search(q))

    @app.get('/app/settings/naics/{code}/keywords')
    def naics_keyword_defaults(request: Request, code: str):
        s = request.app.state.settings
        auth.current_user(s, request)
        with connect(s.db_path) as db:
            defaults = catalog.keywords_for(db, code)
        return JSONResponse(defaults or {'keywords': None})

    @app.get('/app/settings/keyword-hints')
    def keyword_hints(request: Request, q: str = ''):
        s = request.app.state.settings
        auth.current_user(s, request)
        with connect(s.db_path) as db:
            return JSONResponse(catalog.search_hints(db, q))

    @app.get('/app/settings/calendar/connect')
    def calendar_connect(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if not calendar.configured(s):
            raise HTTPException(503, 'Google Calendar is not configured')
        redirect_uri = s.base_url + '/app/settings/calendar/callback'
        url = calendar.authorize_url(s, calendar.oauth_state(s, user['business_id']), redirect_uri)
        return RedirectResponse(url, status_code=303)

    @app.get('/app/settings/calendar/callback')
    def calendar_callback(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if request.query_params.get('error'):
            return RedirectResponse('/app/settings?calendar=disconnected', status_code=303)
        try:
            business_id = calendar.load_oauth_state(s, request.query_params.get('state') or '')
        except Exception:
            raise HTTPException(403, 'Reload the page and try again') from None
        if business_id != user['business_id']:
            raise HTTPException(403, 'Reload the page and try again')
        with connect(s.db_path) as db:
            biz = calendar.load_business(db, business_id)
            try:
                tokens = calendar.exchange_code(
                    s, request.query_params.get('code') or '',
                    s.base_url + '/app/settings/calendar/callback')
                calendar.save_connection(db, biz, tokens, settings=s)
            except calendar.Disconnected:
                return RedirectResponse('/app/settings?calendar=disconnected', status_code=303)
        return RedirectResponse('/app/settings?calendar=connected', status_code=303)

    @app.post('/app/settings/calendar')
    async def calendar_prefs(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        with connect(s.db_path) as db:
            biz = calendar.load_business(db, user['business_id'])
            calendar.save_prefs(db, biz, fields)
        return RedirectResponse('/app/settings?saved=1', status_code=303)

    @app.post('/app/settings/calendar/disconnect')
    async def calendar_disconnect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        with connect(s.db_path) as db:
            calendar.revoke(db, calendar.load_business(db, user['business_id']), settings=s)
        return RedirectResponse('/app/settings?calendar=disconnected', status_code=303)

    @app.get('/book/{token}')
    def book_page(request: Request, token: str):
        s = request.app.state.settings
        return _book_view(request, s, token, confirm=False)

    @app.post('/book/{token}')
    async def book_confirm(request: Request, token: str):
        await form(request)
        s = request.app.state.settings
        return _book_view(request, s, token, confirm=True)

    def _book_view(request, s, token, *, confirm):
        auth.rate_limit(s, auth.client_ip(request), token, 'book')
        with connect(s.db_path) as db:
            try:
                link = calendar.load_book_link(db, token)
            except ValueError:
                raise HTTPException(404, 'That booking link is not valid') from None
            bid, pid, slot_token = link['business_id'], link['person_id'], link['slot_token']
            biz = calendar.load_business(db, bid)
            person = db.execute('SELECT * FROM people WHERE business_id=? AND id=?', (bid, pid)).fetchone()
            if not person:
                raise HTTPException(404, 'That booking link is not valid')
            person = dict(person)
            already = calendar.booked_meeting(db, pid)
            tz_name = (biz or {}).get('calendar_timezone')
            business_name = (biz or {}).get('name') or ''
            page = dict(token=token, when=None, meet_link=None, business_name=business_name)
            if not calendar.connected(biz):
                return render(request, 'book.html', connected=False, already=False, done=False, taken=False, **page)
            if already or link.get('used_at'):
                meeting = already or {}
                return render(request, 'book.html', connected=True, already=True, done=False, taken=False,
                              **{**page, 'when': calendar.format_when(meeting, tz_name),
                                 'meet_link': meeting.get('meet_link')})
            start, end = calendar.parse_slot_token(slot_token)
            when = calendar.format_when({'starts_at': start.isoformat() if start else None}, tz_name)
            page['when'] = when
            if not confirm:
                return render(request, 'book.html', connected=True, already=False, done=False, taken=False, **page)
            try:
                booked = calendar.book(db, biz, person, slot_token, settings=s)
            except calendar.Disconnected:
                return render(request, 'book.html', connected=False, already=False, done=False, taken=False, **page)
            if not booked:
                return render(request, 'book.html', connected=True, already=False, done=False, taken=True, **page)
            calendar.mark_book_link_used(db, token)
            return render(request, 'book.html', connected=True, already=False, done=True, taken=False,
                          **{**page, 'when': calendar.format_when(booked, tz_name),
                             'meet_link': booked.get('meet_link')})

    @app.post('/app/settings/widget-key')
    async def reissue_widget_key(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(widget.reissue_key, s, user['business_id'])
        return RedirectResponse('/app/settings?saved=1', status_code=303)

    @app.get("/widget.js")
    def widget_script():
        return FileResponse(ROOT / "app/static/widget.js", media_type="text/javascript; charset=utf-8")

    @app.get("/widget/config")
    def widget_config(request: Request, key: str = ""):
        origin = widget.request_origin(request.headers.get("origin"), request.headers.get("referer"))
        status, payload, business = widget.config(request.app.state.settings, origin, key)
        return widget_json(request, payload, status, business)

    @app.get("/widget/demo")
    def widget_demo(request: Request, key: str = ""):
        response = templates.TemplateResponse(request=request, name="widget_demo.html", context={"key": key})
        return apply_security_headers(response)

    @app.post("/widget/messages")
    async def widget_send(request: Request):
        content_type = request.headers.get("content-type", "")
        if content_type.split(";")[0] != "application/x-www-form-urlencoded":
            raise HTTPException(415, "Use a form")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 16384:
                raise HTTPException(413, "Form is too large")
        fields = {key: values[0] for key, values in parse_qs(body.decode(), keep_blank_values=True).items()}
        s = request.app.state.settings
        origin = widget.request_origin(request.headers.get("origin"), request.headers.get("referer"))
        ip = auth.client_ip(request)

        def handle():
            return widget.accept(s, origin, ip, fields)

        status, payload, business = await run_in_threadpool(handle)
        return widget_json(request, payload, status, business)

    @app.post('/app/settings')
    async def update_settings(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(board.save_settings, s, user['business_id'], fields)
        return RedirectResponse('/app/settings?saved=1', status_code=303)

    @app.post('/app/settings/agent')
    async def agent_switch(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if fields.get('agent') not in {'on', 'off'}:
            raise HTTPException(400, 'Choose On or Off')
        await run_in_threadpool(business_setup.set_agent, s, user['business_id'], fields['agent'] == 'on')
        next_path = fields.get('next') or '/app/settings'
        if not next_path.startswith('/') or next_path.startswith('//') or '://' in next_path:
            next_path = '/app/settings'
        sep = '&' if '?' in next_path else '?'
        return RedirectResponse(next_path + sep + 'agent=' + fields['agent'], status_code=303)

    @app.post('/app/settings/other-email')
    async def other_email_connect(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        overrides = {'smtp_host': fields.get('other_smtp_host', ''), 'smtp_port': fields.get('other_smtp_port', ''),
                     'imap_host': fields.get('other_imap_host', ''), 'imap_port': fields.get('other_imap_port', '')}
        try:
            await run_in_threadpool(business_setup.connect_other, s, user['business_id'],
                                    fields.get('email', ''), fields.get('app_password', ''), overrides)
        except business_setup.MailboxError as exc:
            return RedirectResponse('/app/settings?mailbox_error=' + exc.code + '#your-mailbox', status_code=303)
        return RedirectResponse('/app/settings?mailbox=connected#your-mailbox', status_code=303)

    @app.post('/app/settings/other-email/disconnect')
    async def other_email_disconnect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(business_setup.disconnect_other, s, user['business_id'])
        return RedirectResponse('/app/settings?mailbox=disconnected#your-mailbox', status_code=303)

    @app.post('/app/settings/materials/upload')
    async def materials_upload_route(request: Request):
        parts = await materials_form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        upload = parts.get('file') or {}
        material_id, error = facts.add_file(s, bid, upload.get('filename') or '',
                                            upload.get('content_type') or '', upload.get('data') or b'')
        if error:
            return RedirectResponse('/app/settings?material_error=' + quote(error) + '#docs', status_code=303)
        await run_in_threadpool(facts.extract, s, bid, material_id)
        return RedirectResponse('/app/settings?material=added#docs', status_code=303)

    @app.post('/app/settings/materials/link')
    async def materials_link_route(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        material_id, error = facts.add_link(s, bid, fields.get('url', ''))
        if error:
            return RedirectResponse('/app/settings?material_error=' + quote(error) + '#docs', status_code=303)
        await run_in_threadpool(facts.extract, s, bid, material_id)
        return RedirectResponse('/app/settings?material=added#docs', status_code=303)

    @app.post('/app/settings/materials/{material_id}/delete')
    async def material_delete_route(request: Request, material_id: str):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(facts.delete_material, s, user['business_id'], material_id)
        return RedirectResponse('/app/settings#docs', status_code=303)

    @app.post('/app/settings/facts/{fact_id}/update')
    async def fact_update_route(request: Request, fact_id: str):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        facts.update_fact(s, user['business_id'], fact_id, fields.get('answer', ''))
        return RedirectResponse('/app/settings#docs', status_code=303)

    @app.post('/app/settings/facts/{fact_id}/delete')
    async def fact_delete_route(request: Request, fact_id: str):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        facts.delete_fact(s, user['business_id'], fact_id)
        return RedirectResponse('/app/settings#docs', status_code=303)

    @app.post('/app/settings/welcome-draft')
    async def welcome_draft(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        if not keys.available(s, bid):
            raise HTTPException(400, 'Add your Anthropic API key in Settings')
        text = (fields.get('welcome_email') or '')[:business_setup.WELCOME_MAX]
        try:
            words = business_setup.parse_keywords(fields.get('keywords', ''))
        except HTTPException:
            words = []
        try:
            draft = await run_in_threadpool(business_setup.draft_welcome, bid, text, fields.get('niche', ''), words)
            note = 'Draft ready. Review it, then Save settings.'
        except Exception as exc:
            log_redacted("Welcome draft failed: %s", exc)
            draft, note = text, "Couldn't write a draft right now. Try again in a minute."
        # The draft replaces the textarea only. It is saved when the owner clicks Save settings.
        return render(request, 'welcome_box.html', welcome_text=draft, welcome_note=note, ai_ready=True)

    @app.post('/app/settings/welcome-test')
    async def welcome_test(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        bid = user['business_id']
        with connect(s.db_path) as db:
            raw = calendar.load_business(db, bid)
        text = (fields.get('welcome_email') or raw['welcome_email'] or '').strip()
        if not text:
            return RedirectResponse('/app/settings?test_email=empty#first', status_code=303)
        if business_setup.mailbox_view(raw)['kind'] is None:
            return RedirectResponse('/app/settings?test_email=no_mailbox#first', status_code=303)
        body = text.replace('{first_name}', 'Alex').replace('{company}', 'Your Company')
        message = outreach.build_message(raw, {'email': user['email']}, 'Test: your first email', body, {})
        send = outreach.default_send(s, raw)
        target = None if (gmail.is_connected(raw) or outlook.is_connected(raw)) else outreach.mailbox(s, raw, 'smtp')
        try:
            await run_in_threadpool(send, target, message)
        except Exception as exc:
            log_redacted("Test welcome email failed: %s", exc)
            return RedirectResponse('/app/settings?test_email=error#first', status_code=303)
        return RedirectResponse('/app/settings?test_email=sent#first', status_code=303)

    @app.post('/app/settings/sign-in/{provider}/unlink')
    async def unlink_sign_in(request: Request, provider: str):
        await form(request)
        if provider not in {'google', 'microsoft'}:
            raise HTTPException(404, 'Unknown sign-in method')
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(auth.unlink_identity, s, user['id'], provider)
        return RedirectResponse('/app/settings?signin=removed', status_code=303)

    @app.post('/app/settings/gmail/connect')
    async def gmail_connect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        url, state, verifier = gmail.connect_url(s, user['id'], user['business_id'])
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(gmail.STATE_COOKIE, state, max_age=600, httponly=True, secure=True, samesite='lax')
        response.set_cookie(gmail.PKCE_COOKIE, verifier, max_age=600, httponly=True, secure=True, samesite='lax')
        return response

    @app.get('/app/settings/gmail/callback')
    def gmail_callback(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if request.query_params.get('error'):
            return RedirectResponse('/app/settings?gmail=error', status_code=303)
        try:
            gmail.finish_connect(
                s, user, request.query_params.get('code', ''),
                request.query_params.get('state', ''),
                request.cookies.get(gmail.STATE_COOKIE, ''),
                request.cookies.get(gmail.PKCE_COOKIE, ''))
        except HTTPException as exc:
            if exc.status_code == 503:
                raise
            return RedirectResponse('/app/settings?gmail=error', status_code=303)
        response = RedirectResponse('/app/settings?gmail=connected', status_code=303)
        response.delete_cookie(gmail.STATE_COOKIE)
        response.delete_cookie(gmail.PKCE_COOKIE)
        return response

    @app.post('/app/settings/gmail/disconnect')
    async def gmail_disconnect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(gmail.disconnect, s, user['business_id'])
        return RedirectResponse('/app/settings?gmail=disconnected', status_code=303)

    @app.post('/app/settings/outlook/connect')
    async def outlook_connect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        url, state, verifier = outlook.connect_url(s, user['id'], user['business_id'])
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(outlook.STATE_COOKIE, state, max_age=600, httponly=True, secure=True, samesite='lax')
        response.set_cookie(outlook.PKCE_COOKIE, verifier, max_age=600, httponly=True, secure=True, samesite='lax')
        return response

    @app.get('/app/settings/outlook/callback')
    def outlook_callback(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        if request.query_params.get('error'):
            return RedirectResponse('/app/settings?outlook=error#your-mailbox', status_code=303)
        try:
            outlook.finish_connect(
                s, user, request.query_params.get('code', ''),
                request.query_params.get('state', ''),
                request.cookies.get(outlook.STATE_COOKIE, ''),
                request.cookies.get(outlook.PKCE_COOKIE, ''))
        except HTTPException as exc:
            if exc.status_code == 503:
                raise
            return RedirectResponse('/app/settings?outlook=error#your-mailbox', status_code=303)
        response = RedirectResponse('/app/settings?outlook=connected#your-mailbox', status_code=303)
        response.delete_cookie(outlook.STATE_COOKIE)
        response.delete_cookie(outlook.PKCE_COOKIE)
        return response

    @app.post('/app/settings/outlook/disconnect')
    async def outlook_disconnect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        await run_in_threadpool(outlook.disconnect, s, user['business_id'])
        return RedirectResponse('/app/settings?outlook=disconnected#your-mailbox', status_code=303)

    @app.post('/app/settings/outlook-calendar/connect')
    async def outlook_calendar_connect(request: Request):
        await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        from . import outlook_calendar
        url, state, verifier = outlook_calendar.connect_url(s, user['id'], user['business_id'])
        response = RedirectResponse(url, status_code=303)
        response.set_cookie(outlook_calendar.STATE_COOKIE, state, max_age=600, httponly=True, secure=True, samesite='lax')
        response.set_cookie(outlook_calendar.PKCE_COOKIE, verifier, max_age=600, httponly=True, secure=True, samesite='lax')
        return response

    @app.get('/app/settings/outlook-calendar/callback')
    def outlook_calendar_callback(request: Request):
        s = request.app.state.settings
        user = auth.current_user(s, request)
        from . import outlook_calendar
        if request.query_params.get('error'):
            return RedirectResponse('/app/settings?calendar=disconnected', status_code=303)
        try:
            outlook_calendar.finish_connect(
                s, user, request.query_params.get('code', ''),
                request.query_params.get('state', ''),
                request.cookies.get(outlook_calendar.STATE_COOKIE, ''),
                request.cookies.get(outlook_calendar.PKCE_COOKIE, ''))
        except HTTPException as exc:
            if exc.status_code == 503:
                raise
            return RedirectResponse('/app/settings?calendar=disconnected', status_code=303)
        response = RedirectResponse('/app/settings?calendar=connected', status_code=303)
        response.delete_cookie(outlook_calendar.STATE_COOKIE)
        response.delete_cookie(outlook_calendar.PKCE_COOKIE)
        return response

    @app.post('/app/settings/apple-calendar/connect')
    async def apple_calendar_connect(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        from . import apple_calendar
        try:
            await run_in_threadpool(apple_calendar.connect_account, s, user['business_id'],
                                     fields.get('apple_id', ''), fields.get('app_password', ''))
        except HTTPException:
            return RedirectResponse('/app/settings?calendar=error', status_code=303)
        return RedirectResponse('/app/settings?calendar=connected', status_code=303)

    @app.post('/app/settings/calendly/connect')
    async def calendly_connect(request: Request):
        fields = await form(request)
        s = request.app.state.settings
        user = auth.current_user(s, request)
        from . import calendly
        try:
            await run_in_threadpool(calendly.connect_account, s, user['business_id'], fields.get('token', ''))
        except HTTPException:
            return RedirectResponse('/app/settings?calendar=error', status_code=303)
        return RedirectResponse('/app/settings?calendar=connected', status_code=303)

    @app.get('/faq')
    @app.get('/terms')
    @app.get('/privacy')
    @app.get('/dpa')
    @app.get('/subprocessors')
    def public_page(request: Request):
        return render(request, request.url.path.strip('/') + '.html')

    @app.get('/api/v1/public/unsubscribe/{token}')
    @app.post('/api/v1/public/unsubscribe/{token}')
    def legacy_unsubscribe_result(request: Request, token: str):
        from app.legacy_unsubscribe import unsubscribe as legacy_unsubscribe
        done = request.method == 'POST'
        email = legacy_unsubscribe(request.app.state.settings, token, apply=done)
        response = render(request, 'unsubscribe.html', email=email, token=token, done=done,
                          unrecognized=email is None, form_action=request.url.path)
        if email is None:
            response.status_code = 400
        return response

    @app.get('/unsubscribe/{token}')
    def unsubscribe_page(request: Request, token: str):
        email = board.unsubscribe(request.app.state.settings, token)
        return render(request, 'unsubscribe.html', email=email, token=token, done=False)

    @app.post('/unsubscribe/{token}')
    async def unsubscribe(request: Request, token: str):
        # The signed bearer token authorizes RFC 8058 one-click POST without a session.
        email = board.unsubscribe(request.app.state.settings, token, apply=True)
        return render(request, 'unsubscribe.html', email=email, token=token, done=True)

    @app.get("/c/{token}")
    def chat_page(request: Request, token: str):
        s = request.app.state.settings
        business, person = chat.person_for(s, token)
        status, view = chat.page(s, token, business, person)
        return templates.TemplateResponse(request=request, name="chat.html", context=view, status_code=status)

    @app.post("/c/{token}/messages")
    async def chat_send(request: Request, token: str):
        origin = request.headers.get("origin")
        if origin == "null" or (origin and origin.rstrip("/") not in allowed_origins(request.app.state.settings)):
            raise HTTPException(403, "Invalid origin")
        content_type = request.headers.get("content-type", "")
        if content_type.split(";")[0] != "application/x-www-form-urlencoded":
            raise HTTPException(415, "Use a form")
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > 16384:
                raise HTTPException(413, "Form is too large")
        fields = {key: values[0] for key, values in parse_qs(body.decode(), keep_blank_values=True).items()}
        s = request.app.state.settings

        def handle():
            business, person = chat.person_for(s, token)
            return chat.accept(s, token, business, person, fields)

        status, view = await run_in_threadpool(handle)
        name = "chat_messages.html" if request.headers.get("hx-request") == "true" else "chat.html"
        return templates.TemplateResponse(request=request, name=name, context=view, status_code=status)

    app.include_router(parser.router)
    return app


app = without_reraise(create_app())
