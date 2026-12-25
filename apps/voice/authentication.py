"""WebSocket-connect-time auth for the voice relay -- reuses the exact same
JWT-cookie mechanism as apps.auth.authentication.CookieJWTAuthentication
(same AccessToken class, same signing key, same claim checks) rather than
inventing a second, parallel auth system for this one endpoint. The only
difference is mechanical: a DRF request has `.COOKIES`/`.headers` properties
already parsed for us; an ASGI WebSocket `scope` gives raw header bytes, so
this module does that parsing itself.
"""
from urllib.parse import parse_qsl

from asgiref.sync import sync_to_async
from django.conf import settings
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken

from apps.auth.tokens import ACCESS_COOKIE_NAME
from apps.common.exceptions import NotFoundError
from apps.users.repositories import UserRepository


class WsAuthResult:
    """Mirrors the shape of the equivalent Node result (src/ws/wsAuth.ts) this
    replaces, adapted to Python -- kept as an explicit small class rather than a
    bare dict/tuple so `result.ok`/`result.reason` read the same way at every
    call site."""

    __slots__ = ("ok", "reason", "user_id", "tenant_id")

    def __init__(self, ok: bool, reason: str | None = None, user_id=None, tenant_id=None):
        self.ok = ok
        self.reason = reason
        self.user_id = user_id
        self.tenant_id = tenant_id


def _get_header(scope: dict, name: bytes) -> bytes | None:
    # ASGI header names are always lowercase bytes (ASGI spec) -- headers is a
    # list of (name, value) byte-tuples, not a dict, since a header name can
    # legally repeat.
    for key, value in scope.get("headers", []):
        if key == name:
            return value
    return None


def _parse_cookie(header_value: str | None, name: str) -> str | None:
    if not header_value:
        return None
    for part in header_value.split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        key, _, value = part.partition("=")
        if key.strip() == name:
            return value.strip()
    return None


def _check_origin(scope: dict) -> bool:
    allowed = settings.CORS_ALLOWED_ORIGINS
    if not allowed:
        # No allow-list configured (e.g. local dev without CORS_ALLOWED_ORIGINS
        # set) -- same "nothing configured, don't block" posture the REST CORS
        # middleware itself takes when the list is empty.
        return True
    origin_header = _get_header(scope, b"origin")
    if not origin_header:
        return False
    return origin_header.decode("latin-1") in allowed


def _verify_token(raw_token: str) -> tuple[str, str] | None:
    """Returns (user_id, tenant_id) or None -- mirrors CookieJWTAuthentication's
    exact checks (same AccessToken class + same claim-presence guard against a
    validly-signed token from a different auth space, e.g. PlatformAdmin's
    admin_token, which shares the signing key but not this claim shape)."""
    try:
        token = AccessToken(raw_token)
    except TokenError:
        return None
    if "userId" not in token or "tenantId" not in token:
        return None
    return token["userId"], token["tenantId"]


@sync_to_async
def _user_exists(user_id: str) -> bool:
    try:
        UserRepository.get_by_id(user_id)
        return True
    except NotFoundError:
        return False


async def authenticate_ws(scope: dict) -> WsAuthResult:
    """The one entry point the consumer calls in connect(). Checks origin, then
    the token cookie, then confirms the user it names still exists -- in that
    order, cheapest check first, so a bad-origin connection never even touches
    the JWT/DB."""
    if not _check_origin(scope):
        return WsAuthResult(ok=False, reason="origin_mismatch")

    cookie_header = _get_header(scope, b"cookie")
    raw_cookie = _parse_cookie(cookie_header.decode("latin-1") if cookie_header else None, ACCESS_COOKIE_NAME)
    if not raw_cookie:
        return WsAuthResult(ok=False, reason="no_cookie")

    claims = _verify_token(raw_cookie)
    if claims is None:
        return WsAuthResult(ok=False, reason="invalid_token")
    user_id, tenant_id = claims

    if not await _user_exists(user_id):
        return WsAuthResult(ok=False, reason="user_not_found")

    return WsAuthResult(ok=True, user_id=user_id, tenant_id=tenant_id)


def parse_query_param(scope: dict, name: str, default: str = "") -> str:
    """ASGI gives the raw query string as bytes on scope["query_string"] --
    Channels' URLRouter only matches on path, so `?lang=...` has to be parsed
    out here rather than in routing.py."""
    query_string = scope.get("query_string", b"").decode("utf-8", errors="ignore")
    params = dict(parse_qsl(query_string))
    return params.get(name, default)
