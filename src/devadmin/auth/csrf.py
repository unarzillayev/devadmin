import hmac

from devadmin.auth.session import Session


def _matches(expected: bytes, value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    return hmac.compare_digest(expected, value.encode("utf-8", "surrogatepass"))


def check_csrf(session: Session, form_value: str | None, header_value: str | None) -> bool:
    if not isinstance(session.csrf, str) or not session.csrf:
        return False
    expected = session.csrf.encode("utf-8")
    form_ok = _matches(expected, form_value)
    header_ok = _matches(expected, header_value)
    return form_ok or header_ok
