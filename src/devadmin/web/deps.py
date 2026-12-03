import hashlib
import logging
from dataclasses import dataclass, field
from http import HTTPStatus
from importlib import resources
from typing import Any
from urllib.parse import quote, urlencode

from itsdangerous import BadData, URLSafeTimedSerializer
from jinja2 import Environment, PackageLoader, StrictUndefined, pass_context
from markupsafe import Markup
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from devadmin.adapters.base import FieldType
from devadmin.auth import SESSION_COOKIE, Session, load_actor
from devadmin.config import AdminConfig
from devadmin.core.listing import scoped_rows
from devadmin.core.site import BoundAdmin, Site
from devadmin.core.values import encodable, parse_scalar
from devadmin.history.service import History

logger = logging.getLogger("devadmin")

SERVER_ERROR = "Something went wrong. The error has been logged."
FLASH_COOKIE = "devadmin_flash"
FLASH_SECONDS = 120
FLASH_LIMIT = 500
REPR_LIMIT = 100


SEARCH_HINT_FIELDS = 3
NAV_FLATTEN_FROM = 4


def short_repr(text: str) -> str:
    return text if len(text) <= REPR_LIMIT else text[: REPR_LIMIT - 1] + "…"


def search_hint(admin: BoundAdmin) -> str:
    labels: list[str] = []
    for entry in admin.search_entries:
        hops = [hop.replace("_", " ") for hop in entry.path.split("__")[:-1]]
        label = " ".join([*hops, entry.field.label]).lower()
        if label not in labels:
            labels.append(label)
    hint = ", ".join(labels[:SEARCH_HINT_FIELDS])
    return hint + ", …" if len(labels) > SEARCH_HINT_FIELDS else hint


@dataclass
class Ctx:
    config: AdminConfig
    site: Site
    adapter: Any
    history: History
    actor: Any | None
    session: Session | None
    form: FormData = field(default_factory=FormData)
    sidebar: list[tuple[str, list[BoundAdmin]]] | None = None

    def groups(self, request: Request) -> list[tuple[str, list[BoundAdmin]]]:
        if self.sidebar is None:
            self.sidebar = self.site.groups(request)
        return self.sidebar


def nav_groups(groups: list[tuple[str, list[BoundAdmin]]]) -> list[tuple[str, list[BoundAdmin]]]:
    singles = sum(1 for _, admins in groups if len(admins) == 1)
    if len(groups) < NAV_FLATTEN_FROM or singles * 2 <= len(groups):
        return groups
    merged = [admin for _, admins in groups for admin in admins]
    return [("", sorted(merged, key=lambda admin: admin.label.lower()))]


class LoginRequired(Exception):
    def __init__(self, response: Response) -> None:
        super().__init__("login required")
        self.response = response


def panel_of(request: Request) -> Any:
    return request.app.state.devadmin


def ctx_of(request: Request) -> Ctx | None:
    return getattr(request.state, "devadmin", None)


def mount_path(request: Request) -> str:
    return quote(request.scope.get("root_path", ""), safe="/").rstrip("/")


_DOT_SEGMENTS = {".": "%2E", "..": "%2E%2E"}


def _segment(part: Any) -> str:
    quoted = quote(str(part), safe="")
    return _DOT_SEGMENTS.get(quoted, quoted)


def url(request: Request, /, *parts: Any, **query: Any) -> str:
    path = mount_path(request) + "/" + "/".join(_segment(part) for part in parts)
    pairs = [(name, str(value)) for name, value in query.items() if value is not None]
    return path + ("?" + urlencode(pairs) if pairs else "")


def requested_path(request: Request) -> str:
    raw = request.scope.get("raw_path")
    path = raw.decode("latin-1") if raw else quote(request.scope["path"])
    query = request.scope.get("query_string", b"").decode("latin-1")
    return path + ("?" + query if query else "")


def client_address(request: Request) -> str | None:
    config = panel_of(request).config
    if config.client_ip is not None:
        try:
            address = config.client_ip(request)
        except Exception:
            logger.exception("client_ip raised")
            return None
        return address if isinstance(address, str) else None
    return request.client.host if request.client is not None else None


def cookie_path(request: Request) -> str:
    return mount_path(request) or "/"


def set_cookie(response: Response, request: Request, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=cookie_path(request),
        secure=panel_of(request).config.secure_cookies,
        httponly=True,
        samesite="strict",
    )


def delete_cookie(response: Response, request: Request, name: str) -> None:
    response.delete_cookie(
        name,
        path=cookie_path(request),
        secure=panel_of(request).config.secure_cookies,
        httponly=True,
        samesite="strict",
    )


async def current_session(request: Request) -> tuple[Session | None, Any | None]:
    panel = panel_of(request)
    session = panel.signer.loads(request.cookies.get(SESSION_COOKIE, ""))
    if session is None:
        return None, None
    actor = await load_actor(panel.config, session)
    if actor is None:
        return None, None
    return session, actor


async def require_actor(request: Request) -> Any:
    session, actor = await current_session(request)
    if actor is None:
        if request.method in ("GET", "HEAD"):
            response = RedirectResponse(url(request, "login", next=requested_path(request)), status_code=303)
        else:
            response = error_page(request, 403, "You are not signed in.")
        if SESSION_COOKIE in request.cookies:
            delete_cookie(response, request, SESSION_COOKIE)
        raise LoginRequired(response)
    ctx = ctx_of(request)
    ctx.actor, ctx.session = actor, session
    return actor


def get_admin(request: Request, key: str) -> BoundAdmin:
    try:
        admin = ctx_of(request).site.get(key)
    except KeyError:
        raise HTTPException(404) from None
    if not admin.options.has_view_permission(request):
        raise HTTPException(404)
    return admin


def parse_key(request: Request, admin: BoundAdmin, raw_pk: str) -> Any:
    pk = ctx_of(request).adapter.parse_pk(admin.info.model, raw_pk)
    if isinstance(pk, str) and admin.pk.type in (FieldType.STR, FieldType.TEXT):
        parse_scalar(admin.pk, pk)
    return pk


async def scoped_object(request: Request, admin: BoundAdmin, pk: Any) -> Any:
    rows = await scoped_rows(admin, ctx_of(request).adapter, [pk], request)
    if not rows:
        raise HTTPException(404)
    return rows[0]


async def get_object(request: Request, admin: BoundAdmin, raw_pk: str) -> Any:
    try:
        pk = parse_key(request, admin, raw_pk)
    except ValueError:
        raise HTTPException(404) from None
    return await scoped_object(request, admin, pk)


def _flash_serializer(request: Request) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        panel_of(request).config.secret_key,
        salt="devadmin.flash",
        signer_kwargs={"digest_method": hashlib.sha256},
    )


def set_flash(response: Response, request: Request, message: str) -> None:
    set_cookie(response, request, FLASH_COOKIE, _flash_serializer(request).dumps(message[:FLASH_LIMIT]), FLASH_SECONDS)


def _read_flash(request: Request) -> str:
    value = request.cookies.get(FLASH_COOKIE)
    if not value:
        return ""
    try:
        message = _flash_serializer(request).loads(value, max_age=FLASH_SECONDS)
    except (BadData, UnicodeError):
        return ""
    return message[:FLASH_LIMIT] if isinstance(message, str) else ""


@pass_context
def _url_global(context: Any, *parts: Any, **query: Any) -> str:
    return url(context["request"], *parts, **query)


def _encodable(value: Any) -> Any:
    if isinstance(value, Markup):
        return Markup(encodable(str(value)))
    if isinstance(value, str):
        return encodable(value)
    return value


def make_templates() -> Environment:
    environment = Environment(
        loader=PackageLoader("devadmin.web", "templates"),
        autoescape=True,
        undefined=StrictUndefined,
        finalize=_encodable,
    )
    environment.globals["url"] = _url_global
    environment.globals["assets"] = _assets_version()
    return environment


def _assets_version() -> str:
    digest = hashlib.sha256()
    static = resources.files("devadmin.web") / "static"
    for name in sorted(entry.name for entry in static.iterdir() if entry.name.endswith((".css", ".js"))):
        digest.update(name.encode())
        digest.update((static / name).read_bytes())
    return digest.hexdigest()[:16]


def _page(request: Request, template: str, status_code: int, ctx: Ctx | None, context: dict) -> HTMLResponse:
    panel = panel_of(request)
    actor = ctx.actor if ctx is not None else None
    signed_in = actor is not None and ctx.session is not None
    values = {
        "request": request,
        "config": panel.config,
        "signed_in": signed_in,
        "actor_repr": panel.config.adapter.repr_of(actor) if signed_in else "",
        "csrf": ctx.session.csrf if signed_in else "",
        "groups": nav_groups(ctx.groups(request)) if signed_in else [],
        "current_key": context.get("key", ""),
        "flash": _read_flash(request) if signed_in else "",
        **context,
    }
    response = HTMLResponse(panel.templates.get_template(template).render(values), status_code=status_code)
    if signed_in and FLASH_COOKIE in request.cookies:
        delete_cookie(response, request, FLASH_COOKIE)
    return response


def render(request: Request, template: str, status_code: int = 200, **context: Any) -> HTMLResponse:
    return _page(request, template, status_code, ctx_of(request), context)


def error_page(request: Request, status_code: int, message: str, bare: bool = False) -> HTMLResponse:
    title = HTTPStatus(status_code).phrase
    ctx = None if bare else ctx_of(request)
    return _page(request, "error.html", status_code, ctx, {"title": title, "message": message})
