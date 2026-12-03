from __future__ import annotations

import logging
import os

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.templating import Jinja2Templates

from . import auth, models

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tesla", tags=["home-tesla"])

templates_dir = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=templates_dir)

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "host",
    "accept-encoding",
}


def get_upstream_url() -> str:
    return os.getenv("HOME_TESLA_UPSTREAM_URL", "http://192.168.1.247:8767").rstrip("/")


def get_request_timeout() -> float:
    try:
        return float(os.getenv("HOME_TESLA_TIMEOUT", "15.0"))
    except ValueError:
        return 15.0


async def authenticate_request(
    request: Request,
) -> tuple[models.HomeSession | None, Response | None]:
    """Verify session authentication and allowlist."""
    session_id = auth.get_session_cookie(request)
    session = None
    if session_id:
        try:
            session = await models.get_session(session_id)
        except Exception:
            session = None

    if not session or not session.is_authenticated:
        accept = request.headers.get("accept", "")
        if "application/json" in accept or request.url.path.startswith(
            "/home/tesla/api"
        ):
            return None, JSONResponse(
                status_code=401,
                content={"detail": "Authentication required"},
            )
        return None, RedirectResponse(url="/home/auth/google/login", status_code=303)

    if not auth.is_email_allowed(session.email):
        return None, templates.TemplateResponse(
            request=request,
            name="unauthorized.html",
            context={
                "email": session.email,
                "name": session.name,
                "allowlist": sorted(auth.get_allowlist()),
            },
            status_code=403,
        )

    return session, None


@router.get("", include_in_schema=False)
async def tesla_root_redirect():
    """Ensure trailing slash for correct relative API resolution."""
    return RedirectResponse(url="/home/tesla/", status_code=303)


@router.get("/api/stream", include_in_schema=False)
async def tesla_stream_proxy(request: Request):
    """Stream Server-Sent Events from upstream Tesla tracker."""
    session, error_response = await authenticate_request(request)
    if error_response:
        return error_response

    is_admin = auth.is_admin_email(session.email) if session else False
    upstream_base = get_upstream_url()
    target_url = f"{upstream_base}/api/stream"
    forward_headers = {
        "x-forwarded-proto": "https",
        "x-forwarded-host": request.headers.get("host", "diederich.ai"),
        "x-forwarded-prefix": "/home/tesla",
        "x-forwarded-role": "admin" if is_admin else "readonly",
    }

    client = httpx.AsyncClient(
        timeout=httpx.Timeout(connect=10.0, read=None, write=10.0, pool=10.0)
    )
    try:
        req = client.build_request("GET", target_url, headers=forward_headers)
        upstream_res = await client.send(req, stream=True)
    except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as e:
        await client.aclose()
        logger.error(f"Tesla stream upstream failed ({target_url}): {e}")
        return JSONResponse(
            status_code=502,
            content={"detail": "Tesla tracker upstream unavailable"},
        )

    async def iter_sse():
        try:
            async for chunk in upstream_res.aiter_raw():
                yield chunk
        finally:
            await upstream_res.aclose()
            await client.aclose()

    return StreamingResponse(
        iter_sse(),
        status_code=upstream_res.status_code,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@router.api_route(
    "/{subpath:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
    include_in_schema=False,
)
async def tesla_proxy(request: Request, subpath: str = ""):
    """Reverse proxy authenticated requests to upstream Tesla live tracker."""
    session, error_response = await authenticate_request(request)
    if error_response:
        return error_response

    is_admin = auth.is_admin_email(session.email) if session else False
    allowed_user_actions = {
        "api/lock",
        "api/unlock",
        "api/trunk",
        "api/frunk",
        "api/sentry",
    }
    if (
        not is_admin
        and request.method in {"POST", "PUT", "DELETE", "PATCH"}
        and not (request.method == "POST" and subpath in allowed_user_actions)
    ):
        user_id = session.email if session else "unknown"
        logger.warning(
            "Blocked mutating %s to Tesla tracker (%s) from read-only user %s",
            request.method,
            subpath,
            user_id,
        )
        return JSONResponse(
            status_code=403,
            content={
                "detail": (
                    "Read-only access: vehicle wake/refresh actions are "
                    "restricted to administrators."
                )
            },
        )

    upstream_base = get_upstream_url()
    target_url = f"{upstream_base}/{subpath}" if subpath else f"{upstream_base}/"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    forward_headers = {}
    for key, value in request.headers.items():
        k_lower = key.lower()
        if k_lower not in HOP_BY_HOP_HEADERS and k_lower != "x-forwarded-proto":
            forward_headers[k_lower] = value

    forward_headers["x-forwarded-proto"] = "https"
    forward_headers["x-forwarded-host"] = request.headers.get("host", "diederich.ai")
    forward_headers["x-forwarded-prefix"] = "/home/tesla"
    forward_headers["x-forwarded-role"] = "admin" if is_admin else "readonly"

    client_ip = request.client.host if request.client else "127.0.0.1"
    existing_forwarded = request.headers.get("x-forwarded-for")
    forward_headers["x-forwarded-for"] = (
        f"{existing_forwarded}, {client_ip}" if existing_forwarded else client_ip
    )

    body = await request.body()
    timeout = get_request_timeout()

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            upstream_res = await client.request(
                method=request.method,
                url=target_url,
                headers=forward_headers,
                content=body if body else None,
                follow_redirects=False,
            )
    except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as e:
        logger.error(f"Tesla tracker upstream connection failed ({target_url}): {e}")
        accept = request.headers.get("accept", "")
        if "application/json" in accept or subpath.startswith("api"):
            return JSONResponse(
                status_code=502,
                content={
                    "detail": "Tesla tracker upstream service unavailable.",
                    "upstream": upstream_base,
                },
            )
        error_html = (
            "<!DOCTYPE html><html><head><title>Tesla Tracker Unavailable</title>"
            "<style>"
            "body{background:#0f172a;color:#f8fafc;font-family:sans-serif;"
            "padding:3rem;text-align:center;}"
            ".card{max-width:550px;margin:0 auto;background:#1e293b;"
            "border:1px solid #334155;border-radius:12px;padding:2rem;}"
            "h2{color:#f87171;}p{color:#94a3b8;line-height:1.6;}"
            "a{color:#38bdf8;text-decoration:none;}"
            "</style></head><body>"
            "<div class='card'><h2>🚗 Tesla Tracker Unavailable</h2>"
            "<p>Unable to connect to the upstream Tesla tracker service at <code>"
            f"{upstream_base}"
            "</code>. Verify that <code>tesla-tracker.service</code> "
            "on Thalos is running.</p>"
            "<p><a href='/home/'>&larr; Return to Home Gateway</a></p>"
            "</div></body></html>"
        )
        return HTMLResponse(status_code=502, content=error_html)

    response_headers = {}
    for key, val in upstream_res.headers.items():
        if key.lower() not in HOP_BY_HOP_HEADERS and key.lower() != "content-encoding":
            response_headers[key] = val

    return Response(
        content=upstream_res.content,
        status_code=upstream_res.status_code,
        headers=response_headers,
        media_type=upstream_res.headers.get("content-type"),
    )
