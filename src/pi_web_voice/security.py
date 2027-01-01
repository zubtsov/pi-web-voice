"""Non-loopback bind guard and zero-buffering token auth middleware for SSE."""

from __future__ import annotations

import hmac
import ipaddress
import logging
from http.cookies import SimpleCookie
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

logger = logging.getLogger(__name__)

_AUTH_COOKIE_NAME = "wk_auth_token"
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_SIDE_EFFECT_GET_PATHS = frozenset(
    {
        "/wk/api/status",
        "/wk/api/host/sandboxes",
        "/wk/api/host/auth/docker",
    }
)


def host_header_allowed(
    host_header: str | None,
    *,
    allowed_hosts: tuple[str, ...] = (),
) -> bool:
    raw = str(host_header or "").strip().lower()
    if not raw:
        return False
    try:
        parsed = urlsplit(f"http://{raw}")
    except ValueError:
        return False
    if (
        parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        return False
    host = (parsed.hostname or "").rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    for allowed in allowed_hosts:
        candidate = str(allowed or "").strip().lower().strip("[]").rstrip(".")
        if candidate and host == candidate:
            return True
    return False


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def origin_matches_host(
    origin: str | None,
    host: str | None,
    *,
    request_scheme: str | None = None,
) -> bool:
    raw_origin = str(origin or "").strip()
    raw_host = str(host or "").strip()
    if not raw_origin or not raw_host:
        return True
    scheme = None
    if request_scheme is not None:
        scheme = str(request_scheme).split(",", 1)[0].strip().lower()
        if scheme not in ("http", "https"):
            return False
    try:
        parsed_origin = urlsplit(raw_origin)
        parsed_host = urlsplit(f"http://{raw_host}")
    except ValueError:
        return False
    if parsed_origin.scheme not in ("http", "https") or not parsed_origin.netloc:
        return False
    if scheme is not None and parsed_origin.scheme != scheme:
        return False
    origin_host = (parsed_origin.hostname or "").rstrip(".")
    host_host = (parsed_host.hostname or "").rstrip(".")
    if not origin_host or origin_host != host_host:
        return False
    try:
        origin_port = parsed_origin.port or _default_port(parsed_origin.scheme)
        host_default_scheme = scheme or parsed_origin.scheme
        host_port = parsed_host.port or _default_port(host_default_scheme)
    except ValueError:
        return False
    return origin_port == host_port


class HostValidationMiddleware:
    """Reject requests whose Host header is not loopback/IP or explicitly allowed."""

    def __init__(self, app: Any, *, allowed_hosts: tuple[str, ...] = ()) -> None:
        self.app = app
        self._allowed_hosts = tuple(allowed_hosts or ())

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            headers = {k.lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()}
            if not host_header_allowed(headers.get(b"host"), allowed_hosts=self._allowed_hosts):
                from starlette.responses import JSONResponse

                resp = JSONResponse({"error": "Invalid Host header"}, status_code=403)
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


class SameOriginMutationMiddleware:
    """Reject cross-site browser mutations on /wk and proxied endpoints."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            method = str(scope.get("method") or "").upper()
            path = str(scope.get("path") or "")
            guarded = method in _MUTATING_METHODS or (
                method in ("GET", "HEAD") and path in _SIDE_EFFECT_GET_PATHS
            )
            if guarded:
                headers = {k.lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()}
                host = headers.get(b"host", "")
                origin = headers.get(b"origin")
                fetch_site = headers.get(b"sec-fetch-site", "").strip().lower()
                scheme = (
                    headers.get(b"x-forwarded-proto", "").split(",", 1)[0].strip().lower()
                    or str(scope.get("scheme") or "http").lower()
                )
                if (
                    fetch_site and fetch_site not in ("same-origin", "none")
                ) or not origin_matches_host(origin, host, request_scheme=scheme):
                    from starlette.responses import JSONResponse

                    resp = JSONResponse({"error": "Cross-site request rejected"}, status_code=403)
                    await resp(scope, receive, send)
                    return
        await self.app(scope, receive, send)


def _is_loopback_host(host: str) -> bool:
    normalized = str(host or "").strip().lower()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1]
    if normalized in {"127.0.0.1", "localhost", "::1"}:
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def validate_bind_security(
    host: str,
    *,
    allow_remote: bool = False,
    auth_token: str | None = None,
) -> str | None:
    """Validate non-loopback binding policy; return a warning string or raise ValueError."""
    if _is_loopback_host(host):
        return None
    if not allow_remote:
        raise ValueError(
            f"Refusing to bind to non-loopback address {host!r} without explicit opt-in. "
            "Pass --allow-remote (or PI_WEB_VOICE_ALLOW_REMOTE=1) and set --auth-token "
            "to protect remote access."
        )
    if not (auth_token and auth_token.strip()):
        warning = (
            f"WARNING: Binding to non-loopback host {host!r} without --auth-token; "
            "anyone who can reach this port can control this voice gateway."
        )
        logger.warning(warning)
        return warning
    return None


class TokenAuthMiddleware:
    """Pure ASGI bearer/query/cookie token guard (zero-buffering for SSE streams)."""

    def __init__(self, app: Any, *, expected_token: str) -> None:
        self.app = app
        self._expected_token = expected_token

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        if path == "/healthz":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v.decode("latin-1") for k, v in scope.get("headers") or ()}
        auth_header = headers.get(b"authorization", "")
        bearer = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""

        query_bytes = scope.get("query_string") or b""
        query_params = parse_qs(query_bytes.decode("latin-1"), keep_blank_values=False)
        query_token = (query_params.get("token", [""])[0] or "").strip()

        cookie_token = ""
        raw_cookie = headers.get(b"cookie", "")
        if raw_cookie:
            jar = SimpleCookie()
            try:
                jar.load(raw_cookie)
                morsel = jar.get(_AUTH_COOKIE_NAME)
                if morsel is not None:
                    cookie_token = unquote(morsel.value).strip()
            except Exception:
                cookie_token = ""

        provided = bearer or query_token or cookie_token
        if not provided or not hmac.compare_digest(provided, self._expected_token):
            from starlette.responses import JSONResponse

            resp = JSONResponse(
                {
                    "detail": (
                        "Authentication required (pass Authorization: Bearer <token> or ?token=...)"
                    )
                },
                status_code=401,
            )
            await resp(scope, receive, send)
            return

        set_cookie_from_query = bool(
            query_token and hmac.compare_digest(query_token, self._expected_token)
        )
        if not set_cookie_from_query:
            await self.app(scope, receive, send)
            return

        is_https = (
            scope.get("scheme") == "https"
            or headers.get(b"x-forwarded-proto", "").strip().lower() == "https"
        )
        secure_flag = "; Secure" if is_https else ""
        cookie_header = (
            f"{_AUTH_COOKIE_NAME}={quote(self._expected_token, safe='')}; "
            f"Path=/; HttpOnly; SameSite=Lax{secure_flag}"
        ).encode("latin-1")

        async def _send_with_cookie(message: dict[str, Any]) -> None:
            if message.get("type") == "http.response.start":
                resp_headers = list(message.get("headers") or ())
                resp_headers.append((b"set-cookie", cookie_header))
                message = {**message, "headers": resp_headers}
            await send(message)

        await self.app(scope, receive, _send_with_cookie)
