import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any

from itsdangerous import BadData, URLSafeTimedSerializer

SESSION_COOKIE = "devadmin_session"
CLOCK_SKEW_SECONDS = 60
_SALT = "devadmin.session"
_CSRF = re.compile(r"[0-9a-f]{64}")
_PWD = re.compile(r"[0-9a-f]{32}")
_PWD_LABEL = b"devadmin.session.pwd\x00"
_KEYS = {"user_pk", "issued_at", "csrf", "pwd"}


@dataclass
class Session:
    user_pk: str
    issued_at: int
    csrf: str
    pwd: str


def new_session(user_pk: Any, pwd: str) -> Session:
    return Session(user_pk=str(user_pk), issued_at=int(time.time()), csrf=secrets.token_hex(32), pwd=pwd)


def password_fingerprint(secret_key: str, password_hash: Any) -> str | None:
    if isinstance(password_hash, str):
        data = password_hash.encode("utf-8", "surrogatepass")
    elif isinstance(password_hash, bytes):
        data = password_hash
    else:
        return None
    if not data:
        return None
    key = secret_key.encode("utf-8", "surrogatepass")
    return hmac.new(key, _PWD_LABEL + data, hashlib.sha256).hexdigest()[:32]


def same_fingerprint(expected: str | None, given: Any) -> bool:
    if expected is None or not isinstance(given, str) or not _PWD.fullmatch(given):
        return False
    return hmac.compare_digest(expected.encode(), given.encode())


class SessionSigner:
    def __init__(self, secret_key: str, max_age: int) -> None:
        if not isinstance(secret_key, str) or len(secret_key) < 16:
            raise ValueError("secret_key must be a string of at least 16 characters")
        self.max_age = max_age
        self._serializer = URLSafeTimedSerializer(
            secret_key, salt=_SALT, signer_kwargs={"digest_method": hashlib.sha256}
        )

    def dumps(self, session: Session) -> str:
        return self._serializer.dumps(
            {"user_pk": session.user_pk, "issued_at": session.issued_at, "csrf": session.csrf, "pwd": session.pwd}
        )

    def loads(self, value: str) -> Session | None:
        if not isinstance(value, str) or not value:
            return None
        try:
            payload, signed_at = self._serializer.loads(value, max_age=None, return_timestamp=True)
        except (BadData, UnicodeError):
            return None
        session = _session_from(payload)
        if session is None or not self._fresh(int(signed_at.timestamp()), session.issued_at):
            return None
        return session

    def _fresh(self, *moments: int) -> bool:
        now = int(time.time())
        return all(now - self.max_age <= moment <= now + CLOCK_SKEW_SECONDS for moment in moments)


def _session_from(payload: Any) -> Session | None:
    if not isinstance(payload, dict) or payload.keys() != _KEYS:
        return None
    user_pk, issued_at, csrf, pwd = payload["user_pk"], payload["issued_at"], payload["csrf"], payload["pwd"]
    if type(user_pk) is not str or not user_pk:
        return None
    if type(issued_at) is not int:
        return None
    if type(csrf) is not str or not _CSRF.fullmatch(csrf):
        return None
    if type(pwd) is not str or not _PWD.fullmatch(pwd):
        return None
    return Session(user_pk=user_pk, issued_at=issued_at, csrf=csrf, pwd=pwd)
