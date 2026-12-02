import hashlib
import hmac
import logging
import re
import secrets
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter
from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from devadmin.auth import SESSION_COOKIE, authenticate, new_session, password_fingerprint
from devadmin.history.records import ActionRecord
from devadmin.web.deps import (
    client_address,
    ctx_of,
    current_session,
    delete_cookie,
    mount_path,
    panel_of,
    render,
    set_cookie,
    url,
)

logger = logging.getLogger("devadmin")

router = APIRouter()

LOGIN_CSRF_COOKIE = "devadmin_csrf"
LOGIN_CSRF_SECONDS = 3600
WRONG_LOGIN = "Wrong email or password."
TOO_MANY_ATTEMPTS = "Too many attempts. Try again later."
FORM_EXPIRED = "The form has expired. Please try again."
_TOKEN = re.compile(r"[0-9a-f]{64}")
_ACTOR_REPR_LENGTH = 255


def _serializer(request: Request) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        panel_of(request).config.secret_key,
        salt="devadmin.login-csrf",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def _login_token(request: Request) -> str | None:
    value = request.cookies.get(LOGIN_CSRF_COOKIE)
    if not value:
        return None
    try:
        token = _serializer(request).loads(value, max_age=LOGIN_CSRF_SECONDS)
    except (BadData, UnicodeError):
        return None
    return token if isinstance(token, str) and _TOKEN.fullmatch(token) else None


def _login_page(request: Request, status_code: int = 200, error: str = "", login: str = "", next: str = "") -> Response:
    token = _login_token(request) or secrets.token_hex(32)
    response = render(request, "login.html", status_code, error=error, login=login, next=next, login_csrf=token)
    set_cookie(response, request, LOGIN_CSRF_COOKIE, _serializer(request).dumps(token), LOGIN_CSRF_SECONDS)
    return response


def _field(form: Any, name: str) -> str:
    value = form.get(name)
    return value if isinstance(value, str) else ""


def safe_next(request: Request, target: str) -> str | None:
    if not target or not target.isprintable() or "\\" in target or not target.startswith("/"):
        return None
    if target.startswith("//"):
        return None
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return None
    root = mount_path(request)
    if root and parts.path != root and not parts.path.startswith(root + "/"):
        return None
    if any(segment in (".", "..") for segment in unquote(parts.path).split("/")):
        return None
    return target


async def _record(request: Request, kind: str, actor_id: str | None, actor_repr: str) -> None:
    action = ActionRecord(
        actor_id=actor_id,
        actor_repr=actor_repr[:_ACTOR_REPR_LENGTH],
        kind=kind,
        summary="",
        source="panel",
        ip=client_address(request),
        meta={},
    )
    try:
        await panel_of(request).adapter.history.insert(action, [])
    except Exception:
        logger.exception("could not record the %s action", kind)


@router.get("/login")
async def login_form(request: Request) -> Response:
    _, actor = await current_session(request)
    if actor is not None:
        return RedirectResponse(url(request), status_code=303)
    return _login_page(request, next=request.query_params.get("next", ""))


@router.post("/login")
async def login(request: Request) -> Response:
    panel = panel_of(request)
    config = panel.config
    form = ctx_of(request).form
    login_value, password, next_value = _field(form, "login"), _field(form, "password"), _field(form, "next")
    expected = _login_token(request)
    submitted = _field(form, "_csrf")
    if expected is None or not hmac.compare_digest(
        expected.encode(), submitted.encode("utf-8", "surrogatepass")
    ):
        return _login_page(request, 403, FORM_EXPIRED, login_value, next_value)
    typed_login = login_value.strip()
    limiter = config.login_rate_limiter
    if limiter is not None and await limiter(request, typed_login.casefold()) is False:
        return _login_page(request, 429, TOO_MANY_ATTEMPTS, login_value, next_value)
    user = await authenticate(config, login_value, password)
    pwd = None if user is None else password_fingerprint(config.secret_key, getattr(user, config.password_field))
    if pwd is None:
        await _record(request, "login_failed", None, typed_login)
        return _login_page(request, 401, WRONG_LOGIN, login_value, next_value)
    adapter = panel.adapter
    pk = adapter.pk_of(user)
    response = RedirectResponse(safe_next(request, next_value) or url(request), status_code=303)
    set_cookie(response, request, SESSION_COOKIE, panel.signer.dumps(new_session(pk, pwd)), config.session_seconds)
    delete_cookie(response, request, LOGIN_CSRF_COOKIE)
    await _record(request, "login", str(pk), adapter.repr_of(user))
    return response


@router.post("/logout")
async def logout(request: Request) -> Response:
    response = RedirectResponse(url(request, "login"), status_code=303)
    delete_cookie(response, request, SESSION_COOKIE)
    return response
