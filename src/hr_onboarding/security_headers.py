"""
Security headers for both portals, set on every response by the app itself (so they hold wherever the
app runs, not only behind CloudFront), and AllowedHosts, the shared check that the app only answers
requests for its own domain.

The Content-Security-Policy is strict because the pages need nothing from other sites: scripts, styles
and the React/Cropper libraries are our own files (assets.py), so there is no 'unsafe-inline' and no
'unsafe-eval'. The only other address is the documents bucket, written as the page's own settings
give it (S3_DOCUMENTS_BUCKET, AWS_REGION):

  employee portal  connect-src: the bucket (the browser uploads each file there)
  HR portal        img-src and frame-src: the bucket (a document opens through a 5-minute link
                   that the app redirects to); it uploads nothing, so connect-src stays 'self'
"""

import os

from starlette.responses import Response

HSTS = "max-age=31536000; includeSubDomains"


def documents_origin():
    """https://<bucket>.s3.<region>.amazonaws.com, or "" when the documents are not in S3 (local run)."""

    bucket, region = os.environ.get("S3_DOCUMENTS_BUCKET", "").strip(), os.environ.get("AWS_REGION", "").strip()
    backend = os.environ.get("STORAGE_BACKEND", "local").strip().lower() or "local"

    if backend == "local" or not bucket or not region:
        return ""

    return f"https://{bucket}.s3.{region}.amazonaws.com"


def policy(portal):
    """The Content-Security-Policy text for "onboarding" or "hr"."""

    bucket = documents_origin()

    if portal == "onboarding":
        directives = [
            "default-src 'self'",
            "script-src 'self'",
            f"connect-src 'self' {bucket}".strip(),
            "img-src 'self' data: blob:",
        ]
    else:
        directives = [
            "default-src 'self'",
            "script-src 'self'",
            "connect-src 'self'",
            f"img-src 'self' data: blob: {bucket}".strip(),
            f"frame-src 'self' {bucket}".strip(),
        ]

    # frame-ancestors: no other site may put the page in a frame. The HR portal frames its own
    # document files (the certificate / payslip viewer), and a response says who may frame it, so
    # its pages must allow 'self'; with 'none' the viewer shows "localhost refused to connect".
    ancestors = "'self'" if portal == "hr" else "'none'"
    directives += [f"frame-ancestors {ancestors}", "base-uri 'self'", "form-action 'self'"]

    return "; ".join(directives)


class AllowedHosts:
    """ASGI middleware, shared by both portals: reject any request whose Host header is not in
    ALLOWED_HOSTS (a comma-separated environment variable). Empty ALLOWED_HOSTS checks nothing,
    so a deployment without a domain yet (or a laptop) is unaffected.

    /health is exempt: the Lambda Web Adapter calls it directly on localhost to see if the
    function is ready, with whatever Host a local HTTP client sends, not the public domain.

    Behind CloudFront with the origin request policy this project's setup guide uses
    (AllViewerExceptHostHeader), the Host header the app sees is the Lambda Function URL's own
    hostname, not the domain a visitor typed - CloudFront substitutes its own origin's Host before
    forwarding the request. So ALLOWED_HOSTS would need to list that Function URL hostname to mean
    anything in that setup, not the public domain; left empty, it checks nothing either way."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        allowed = {host.strip().lower() for host in os.environ.get("ALLOWED_HOSTS", "").split(",") if host.strip()}

        if scope["type"] == "http" and allowed and scope["path"] != "/health":
            headers = dict(scope.get("headers") or [])
            host = headers.get(b"host", b"").decode(errors="replace").split(":")[0].lower()

            if host not in allowed:
                response = Response("Not found", status_code=404, media_type="text/plain",
                                     headers={"Cache-Control": "no-store"})
                return await response(scope, receive, send)

        await self.app(scope, receive, send)


class SecurityHeaders:
    """ASGI middleware: the same headers on every response, whatever the route (errors and redirects too)."""

    def __init__(self, app, portal):
        self.app = app
        self.portal = portal

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        headers = [
            (b"content-security-policy", policy(self.portal).encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"referrer-policy", b"no-referrer"),
            (b"strict-transport-security", HSTS.encode()),
            (b"permissions-policy", b"camera=(self), microphone=(), geolocation=()"),
        ]
        names = {name for name, _ in headers}

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                kept = [(name, value) for name, value in message.get("headers", []) if name.lower() not in names]
                message = {**message, "headers": kept + headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)
