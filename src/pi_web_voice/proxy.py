"""HTTP + zero-buffer SSE reverse proxy and HTML extension injector for ``pi-web``."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import anyio
import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse

from pi_web_voice.bootstrap_page import render_bootstrap_html

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)

_INJECTION_SNIPPET = (
    '\n<link rel="stylesheet" href="/wk/assets/wilhelm-extension.css" />'
    '\n<script src="/wk/assets/wilhelm-extension.js" defer></script>\n'
)

_BODY_CLOSE_RE = re.compile(rb"</body>", re.IGNORECASE)


class _UpstreamStreamingResponse(StreamingResponse):
    """Streaming response that always closes the upstream response on exit."""

    def __init__(self, *args: Any, upstream_resp: httpx.Response, **kwargs: Any) -> None:
        self._upstream_resp = upstream_resp
        super().__init__(*args, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self._upstream_resp.aclose()


def inject_extension_assets(html_bytes: bytes) -> bytes:
    """Insert Wilhelm's CSS/JS tags before ``</body>`` (idempotent)."""
    if b"/wk/assets/wilhelm-extension.js" in html_bytes:
        return html_bytes
    snippet = _INJECTION_SNIPPET.encode("utf-8")
    matches = list(_BODY_CLOSE_RE.finditer(html_bytes))
    if matches:
        pos = matches[-1].start()
        return html_bytes[:pos] + snippet + html_bytes[pos:]
    return html_bytes + snippet


def should_inject_html(path: str, content_type: str) -> bool:
    """Return True when ``path`` is a Pi Web document response that should load the extension."""
    if "text/html" not in content_type.lower():
        return False
    clean = "/" + path.lstrip("/")
    if clean.startswith("/api/") or clean.startswith("/html-preview/"):
        return False
    return True


def _strip_token_from_url(raw_url: str) -> str:
    parsed = urlsplit(raw_url)
    if not parsed.query:
        return raw_url
    pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if not any(key == "token" for key, _value in pairs):
        return raw_url
    filtered = [(key, value) for key, value in pairs if key != "token"]
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path, urlencode(filtered), parsed.fragment)
    )


def rewrite_upstream_headers(request: Request, upstream_url: str) -> dict[str, str]:
    """Forward client Host/Origin unchanged so upstream host/CSRF checks remain effective."""
    parsed = urlsplit(upstream_url)
    headers: dict[str, str] = {}
    for key, value in request.headers.items():
        lower = key.lower()
        if lower in _HOP_BY_HOP_HEADERS or lower in ("content-length", "accept-encoding"):
            continue
        headers[key] = _strip_token_from_url(value) if lower == "referer" else value
    if not any(key.lower() == "host" for key in headers):
        headers["Host"] = parsed.netloc
    # Avoid compressed HTML so injection never has to decode br/gzip.
    headers["Accept-Encoding"] = "identity"
    return headers


def rewrite_redirect_location(location: str, upstream_url: str) -> str:
    """Keep upstream-pointing redirects on the gateway origin instead of leaking upstream port."""
    upstream_origin = urlsplit(upstream_url)
    target = urlsplit(location)
    if (
        target.scheme == upstream_origin.scheme
        and target.netloc == upstream_origin.netloc
        and target.netloc
    ):
        relative = target.path or "/"
        if target.query:
            relative += f"?{target.query}"
        if target.fragment:
            relative += f"#{target.fragment}"
        return relative
    return location


def apply_response_headers(
    response: Response,
    upstream_headers: httpx.Headers,
    *,
    upstream_url: str,
    drop_length: bool = False,
) -> None:
    """Copy upstream headers onto ``response``, preserving duplicate ``Set-Cookie`` headers."""
    for key, value in upstream_headers.multi_items():
        lower = key.lower()
        if lower in _HOP_BY_HOP_HEADERS or lower == "content-type":
            continue
        if drop_length and lower in ("content-length", "content-encoding"):
            continue
        if lower == "location":
            value = rewrite_redirect_location(value, upstream_url)
        if lower == "set-cookie":
            response.headers.append(key, value)
        else:
            response.headers[key] = value


class PiWebProxy:
    """Reverse-proxies requests and SSE streams to ``pi-web`` with HTML extension injection."""

    def __init__(
        self,
        bridge: Any,
        *,
        bootstrap_title: str,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._bridge = bridge
        self._bootstrap_title = bootstrap_title
        self._owns_client = http_client is None
        self._client = http_client

    def get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(connect=10.0, read=None, write=30.0, pool=10.0),
            )
        return self._client

    _get_client = get_client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def handle(self, request: Request) -> Response:
        upstream_base = self._bridge.upstream_url
        path = request.url.path
        accept = (request.headers.get("accept") or "").lower()
        is_browser_doc = request.method == "GET" and (
            path in ("/", "/index.html") or ("text/html" in accept and not path.startswith("/api/"))
        )

        if not upstream_base:
            if is_browser_doc:
                return HTMLResponse(
                    render_bootstrap_html(title=self._bootstrap_title), status_code=200
                )
            snap = await anyio.to_thread.run_sync(self._bridge.snapshot)
            return JSONResponse(
                {"error": snap.message, "bridge": snap.to_dict()},
                status_code=503,
            )

        raw_path_value = request.scope.get("raw_path")
        if isinstance(raw_path_value, (bytes, bytearray)) and raw_path_value:
            upstream_path = raw_path_value.decode("latin-1")
            if not upstream_path.startswith("/"):
                upstream_path = "/" + upstream_path.lstrip("/")
        else:
            upstream_path = path
        target_url = f"{upstream_base}{upstream_path}"
        if request.url.query:
            raw_query = request.url.query
            pairs = parse_qsl(raw_query, keep_blank_values=True)
            if any(k == "token" for k, _value in pairs):
                filtered = [(k, v) for k, v in pairs if k != "token"]
                if filtered:
                    target_url += "?" + urlencode(filtered)
            else:
                target_url += "?" + raw_query

        client = self._get_client()
        fwd_headers = rewrite_upstream_headers(request, upstream_base)
        content_length = request.headers.get("content-length")
        has_body = request.method not in ("GET", "HEAD") and (
            content_length not in (None, "0") or bool(request.headers.get("transfer-encoding"))
        )
        content: Any = None
        if has_body:
            if content_length is not None:
                fwd_headers["Content-Length"] = content_length

            async def _stream_body():
                # Let body-limit and disconnect errors propagate so httpx
                # aborts the upstream request instead of sending a truncated body.
                async for chunk in request.stream():
                    if chunk:
                        yield chunk

            content = _stream_body()

        try:
            upstream_req = client.build_request(
                request.method,
                target_url,
                headers=fwd_headers,
                content=content,
            )
            upstream_resp = await client.send(upstream_req, stream=True)
        except httpx.HTTPError as exc:
            note_err = getattr(self._bridge, "note_upstream_error", None)
            if callable(note_err):
                note_err(str(exc))
            if is_browser_doc:
                return HTMLResponse(
                    render_bootstrap_html(title=self._bootstrap_title), status_code=200
                )
            snap = await anyio.to_thread.run_sync(self._bridge.snapshot)
            return JSONResponse(
                {
                    "error": f"Pi Web upstream unavailable ({exc})",
                    "bridge": snap.to_dict(),
                },
                status_code=502,
            )

        content_type = upstream_resp.headers.get("content-type", "")
        if "text/event-stream" in content_type.lower():

            async def _stream_sse():
                try:
                    async for chunk in upstream_resp.aiter_bytes():
                        if chunk:
                            yield chunk
                except httpx.HTTPError:
                    pass

            stream_resp = _UpstreamStreamingResponse(
                _stream_sse(),
                upstream_resp=upstream_resp,
                status_code=upstream_resp.status_code,
                media_type="text/event-stream",
            )
            apply_response_headers(
                stream_resp,
                upstream_resp.headers,
                upstream_url=upstream_base,
                drop_length=True,
            )
            return stream_resp

        no_body = request.method == "HEAD" or upstream_resp.status_code in (204, 205, 304)
        if no_body:
            await upstream_resp.aclose()
            resp = Response(
                status_code=upstream_resp.status_code,
                media_type=content_type or None,
            )
            apply_response_headers(
                resp,
                upstream_resp.headers,
                upstream_url=upstream_base,
                drop_length=False,
            )
            return resp

        if should_inject_html(path, content_type):
            try:
                raw_body = await upstream_resp.aread()
            finally:
                await upstream_resp.aclose()
            raw_body = inject_extension_assets(raw_body)
            resp = Response(
                content=raw_body,
                status_code=upstream_resp.status_code,
                media_type=content_type or None,
            )
            apply_response_headers(
                resp,
                upstream_resp.headers,
                upstream_url=upstream_base,
                drop_length=True,
            )
            return resp

        async def _stream_response():
            try:
                async for chunk in upstream_resp.aiter_bytes():
                    if chunk:
                        yield chunk
            except httpx.HTTPError:
                pass

        resp = _UpstreamStreamingResponse(
            _stream_response(),
            upstream_resp=upstream_resp,
            status_code=upstream_resp.status_code,
            media_type=content_type or None,
        )
        apply_response_headers(
            resp,
            upstream_resp.headers,
            upstream_url=upstream_base,
            drop_length=bool(upstream_resp.headers.get("content-encoding")),
        )
        return resp
