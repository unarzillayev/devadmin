import logging
from typing import Any

from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from devadmin.auth import check_csrf, ip_allowed
from devadmin.web.deps import SERVER_ERROR, Ctx, LoginRequired, client_address, error_page, require_actor

logger = logging.getLogger("devadmin")

SECURITY_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"x-frame-options", b"DENY"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
    (
        b"content-security-policy",
        b"default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
    ),
]
_SECURITY_NAMES = frozenset(name for name, _ in SECURITY_HEADERS)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_PUBLIC_PATHS = frozenset({"/login"})
_STATIC_PREFIX = "/static/"
_PUBLIC_FORM_TYPE = "application/x-www-form-urlencoded"
WEBSOCKET_POLICY_VIOLATION = 1008
MAX_BODY_BYTES = 10 * 1024 * 1024
MAX_PUBLIC_BODY_BYTES = 64 * 1024


def route_path(scope: Scope) -> str:
    path = scope["path"]
    root = scope.get("root_path", "")
    if root and path.startswith(root):
        return path[len(root):] or "/"
    return path


def _plain_static_path(path: str) -> bool:
    return all(segment not in ("", ".", "..") for segment in path[len(_STATIC_PREFIX):].split("/"))


def _replay(body: bytes, receive: Receive) -> Receive:
    sent = False

    async def replayed() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return replayed


class _TooLarge(Exception):
    pass


async def _read_body(request: Request, limit: int) -> bytes:
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise _TooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


class Guard:
    def __init__(self, app: ASGIApp, panel: Any) -> None:
        self.app = app
        self.panel = panel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": WEBSOCKET_POLICY_VIOLATION, "reason": ""})
            return
        if scope["type"] != "http":
            return
        started = False

        async def secured(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in _SECURITY_NAMES
                ]
                message = {**message, "headers": [*headers, *SECURITY_HEADERS]}
            await send(message)

        try:
            await self._guard(scope, receive, secured)
        except ClientDisconnect:
            return
        except Exception:
            if started:
                raise
            logger.exception("devadmin request failed")
            await self._server_error(scope)(scope, receive, secured)

    def _server_error(self, scope: Scope) -> Any:
        try:
            return error_page(Request(scope), 500, SERVER_ERROR, bare=True)
        except Exception:
            logger.exception("devadmin error page failed")
            return PlainTextResponse(SERVER_ERROR, status_code=500)

    async def _guard(self, scope: Scope, receive: Receive, send: Send) -> None:
        panel = self.panel
        config = panel.config
        request = Request(scope, receive)
        if config.allowed_ips and not ip_allowed(config.allowed_ips, client_address(request)):
            await error_page(request, 403, "Access from your address is not allowed.", bare=True)(scope, receive, send)
            return
        path = route_path(scope)
        if path.startswith(_STATIC_PREFIX):
            if not _plain_static_path(path):
                await error_page(request, 404, "This page does not exist.", bare=True)(scope, receive, send)
                return
            await self.app(scope, receive, send)
            return
        await panel.ready()
        ctx = Ctx(config, panel.site, config.adapter, panel.history, None, None)
        scope.setdefault("state", {})["devadmin"] = ctx
        public = path in _PUBLIC_PATHS
        if not public:
            try:
                await require_actor(request)
            except LoginRequired as refused:
                await refused.response(scope, receive, send)
                return
        if scope["method"] in _SAFE_METHODS:
            await self.app(scope, receive, send)
            return
        if public and _media_type(request) != _PUBLIC_FORM_TYPE:
            await error_page(request, 415, "Send the form as application/x-www-form-urlencoded.")(
                scope, receive, send
            )
            return
        try:
            body = await _read_body(request, MAX_PUBLIC_BODY_BYTES if public else MAX_BODY_BYTES)
            ctx.form = await Request(scope, _replay(body, receive)).form()
        except _TooLarge:
            await error_page(request, 413, "The request is too large.")(scope, receive, send)
            return
        except HTTPException as exc:
            await error_page(request, exc.status_code, "The form could not be read.")(scope, receive, send)
            return
        try:
            if not public and not check_csrf(
                ctx.session, _text(ctx.form.get("_csrf")), request.headers.get("x-csrf-token")
            ):
                await error_page(request, 403, "The form has expired. Reload the page and try again.")(
                    scope, receive, send
                )
                return
            await self.app(scope, _replay(body, receive), send)
        finally:
            await ctx.form.close()
