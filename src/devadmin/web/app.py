import ipaddress
import logging
from typing import Any

from fastapi import FastAPI
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.staticfiles import StaticFiles

import devadmin.history
from devadmin.auth import SessionSigner
from devadmin.config import AdminConfig
from devadmin.core.listing import BadRequest
from devadmin.core.options import ConfigError
from devadmin.core.site import Site
from devadmin.history.service import History
from devadmin.web import views_auth, views_form, views_history, views_list
from devadmin.web.deps import error_page, make_templates
from devadmin.web.guard import Guard

logger = logging.getLogger("devadmin")


class Panel:
    def __init__(self, config: AdminConfig) -> None:
        self.config = config
        self.adapter = config.adapter
        self.site = Site(config)
        self.history = History(config.adapter, sensitive_for=self._sensitive_fields)
        self.templates = make_templates()
        self.signer: SessionSigner | None = None

    def build(self) -> None:
        if self.signer is not None:
            return
        self.site.build()
        self.signer = SessionSigner(self.config.secret_key, max_age=self.config.session_seconds)

    async def ready(self) -> None:
        self.build()

    def _sensitive_fields(self, model_key: str) -> set[str]:
        self.build()
        return self.site.sensitive_fields(model_key)


def _bind_history(panel: Panel) -> None:
    bound = devadmin.history.bound()
    if bound is None:
        devadmin.history.bind(panel.history)
        return
    owner = getattr(getattr(bound, "sensitive_for", None), "__self__", None)
    if isinstance(owner, Panel) and owner.config is panel.config:
        return
    logger.warning(
        "devadmin.history is already bound and stays as it is; code that records history for this panel"
        " must use admin.state.devadmin.history"
    )


def _check_allowed_ips(allowed: Any) -> None:
    if not isinstance(allowed, (list, tuple)):
        return
    for entry in allowed:
        if not isinstance(entry, str):
            continue
        try:
            ipaddress.ip_network(entry, strict=False)
        except ValueError:
            raise ConfigError(f"AdminConfig.allowed_ips: {entry!r} is not an address or a network") from None


_MESSAGES = {
    403: "You are not allowed to do this.",
    404: "This page does not exist.",
    405: "This method is not allowed here.",
}


async def _http_error(request: Request, exc: HTTPException) -> Response:
    message = _MESSAGES.get(exc.status_code, "The request could not be handled.")
    response = error_page(request, exc.status_code, message)
    response.headers.update(exc.headers or {})
    return response


async def _bad_request(request: Request, exc: BadRequest) -> Response:
    return error_page(request, 400, str(exc))


def create_admin(config: AdminConfig) -> FastAPI:
    _check_allowed_ips(config.allowed_ips)
    panel = Panel(config)
    _bind_history(panel)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.devadmin = panel
    app.add_middleware(Guard, panel=panel)
    app.add_exception_handler(HTTPException, _http_error)
    app.add_exception_handler(BadRequest, _bad_request)
    app.include_router(views_auth.router)
    app.include_router(views_list.router)
    app.include_router(views_form.router)
    app.include_router(views_history.router)
    app.mount("/static", StaticFiles(packages=[("devadmin.web", "static")]), name="static")
    return app
