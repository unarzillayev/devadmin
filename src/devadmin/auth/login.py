import asyncio
import inspect
import logging
from time import monotonic
from typing import Any

from devadmin.adapters.base import Filter, Query
from devadmin.auth.session import Session, password_fingerprint, same_fingerprint
from devadmin.config import AdminConfig

MAX_LOGIN_LENGTH = 320
MAX_PASSWORD_LENGTH = 4096
DUMMY_HASH_RETRY_SECONDS = 60
_DUMMY_HASH_SAMPLE = 50
_DUMMY_HASH = "_devadmin_dummy_hash"
_DUMMY_HASH_MISS_UNTIL = "_devadmin_dummy_hash_miss_until"

logger = logging.getLogger("devadmin")


def user_model(config: AdminConfig) -> Any:
    for info in config.adapter.list_models():
        if info.key == config.user_model:
            return info.model
    raise LookupError(f"unknown user model {config.user_model!r}")


_user_model = user_model


def _may_enter(config: AdminConfig, model: Any, user: Any) -> bool:
    if getattr(user, config.access_flag) is not True:
        return False
    if any(field.name == "is_active" for field in config.adapter.describe(model)):
        return getattr(user, "is_active") is True
    return True


def filter_query(*filters: Filter) -> Query:
    return Query(filters=list(filters), search=[], ordering=[], joins=[])


_query = filter_query


def _close_abandoned(future: asyncio.Future) -> None:
    if future.cancelled() or future.exception() is not None:
        return
    result = future.result()
    if inspect.iscoroutine(result):
        result.close()


async def _call_in_thread(verify: Any, password: str, stored_hash: Any) -> Any:
    call = asyncio.ensure_future(asyncio.to_thread(verify, password, stored_hash))
    try:
        return await asyncio.shield(call)
    except asyncio.CancelledError:
        call.add_done_callback(_close_abandoned)
        raise


async def _verify(config: AdminConfig, password: str, stored_hash: Any) -> bool:
    verify = config.verify_password
    try:
        if inspect.iscoroutinefunction(verify):
            result = await verify(password, stored_hash)
        else:
            result = await _call_in_thread(verify, password, stored_hash)
            if inspect.isawaitable(result):
                result = await result
    except Exception as exc:
        logger.warning("verify_password raised %s", type(exc).__name__)
        return False
    return result is True


async def _find_user(config: AdminConfig, model: Any, login: str) -> Any | None:
    field = next(field for field in config.adapter.describe(model) if field.name == config.login_field)
    if field.max_length is not None and len(login) > field.max_length:
        return None
    try:
        exact = await config.adapter.query(model, _query(Filter(config.login_field, "eq", login)), 0, 2)
    except Exception:
        exact = []
    if exact:
        return exact[0] if len(exact) == 1 else None
    folded = await config.adapter.query(model, _query(Filter(config.login_field, "iexact", login)), 0, 2)
    return folded[0] if len(folded) == 1 else None


async def _dummy_hash(config: AdminConfig, model: Any) -> Any | None:
    remembered = getattr(config, _DUMMY_HASH, None)
    if remembered:
        return remembered
    if monotonic() < getattr(config, _DUMMY_HASH_MISS_UNTIL, float("-inf")):
        return None
    rows = await config.adapter.query(
        model, _query(Filter(config.password_field, "isnull", False)), 0, _DUMMY_HASH_SAMPLE
    )
    for row in rows:
        stored_hash = getattr(row, config.password_field)
        if stored_hash:
            setattr(config, _DUMMY_HASH, stored_hash)
            return stored_hash
    setattr(config, _DUMMY_HASH_MISS_UNTIL, monotonic() + DUMMY_HASH_RETRY_SECONDS)
    return None


async def authenticate(config: AdminConfig, login: str, password: str) -> Any | None:
    if not isinstance(login, str) or not isinstance(password, str):
        return None
    login = login.strip()
    if not login or not password:
        return None
    if "\x00" in login or len(login) > MAX_LOGIN_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
        return None
    model = _user_model(config)
    user = await _find_user(config, model, login)
    if user is None:
        dummy_hash = await _dummy_hash(config, model)
        if dummy_hash:
            await _verify(config, password, dummy_hash)
        return None
    stored_hash = getattr(user, config.password_field)
    if not stored_hash:
        return None
    verified = await _verify(config, password, stored_hash)
    setattr(config, _DUMMY_HASH, stored_hash)
    if not verified or not _may_enter(config, model, user):
        return None
    return user


async def load_actor(config: AdminConfig, session: Session) -> Any | None:
    model = _user_model(config)
    if not isinstance(session.user_pk, str):
        return None
    try:
        pk = config.adapter.parse_pk(model, session.user_pk)
    except ValueError:
        return None
    user = await config.adapter.get(model, pk)
    if user is None or not _may_enter(config, model, user):
        return None
    expected = password_fingerprint(config.secret_key, getattr(user, config.password_field))
    if not same_fingerprint(expected, session.pwd):
        return None
    return user
