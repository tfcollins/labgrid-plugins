"""ASGI ingress limit for destructive recovery image uploads."""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .config import settings

# Account for multipart boundaries and the form-field headers without materially
# reducing the configured maximum raw image size.
_MULTIPART_OVERHEAD_BYTES = 1024 * 1024


class RecoveryUploadLimitMiddleware:
    """Reject oversized or chunked recovery uploads before multipart parsing.

    Starlette spools multipart files before route handlers run. Recovery images
    can be many GiB, so enforce their declared request size at ASGI ingress and
    require Content-Length instead of accepting unbounded chunked uploads.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._is_recovery_upload(scope):
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope["headers"]}
        content_length = headers.get(b"content-length")
        if content_length is None:
            await self._send_error(
                scope, receive, send, 411, "recovery uploads require Content-Length"
            )
            return
        try:
            size = int(content_length)
        except ValueError:
            await self._send_error(scope, receive, send, 400, "invalid Content-Length")
            return

        maximum = settings.recovery_upload_max_bytes + _MULTIPART_OVERHEAD_BYTES
        if size > maximum:
            await self._send_error(
                scope, receive, send, 413, "custom image exceeds upload size limit"
            )
            return
        await self.app(scope, receive, send)

    @staticmethod
    def _is_recovery_upload(scope: Scope) -> bool:
        return (
            scope["type"] == "http"
            and scope["method"] == "POST"
            and scope["path"].startswith("/api/places/")
            and scope["path"].endswith("/recover")
            and any(
                key.lower() == b"content-type" and b"multipart/form-data" in value.lower()
                for key, value in scope["headers"]
            )
        )

    @staticmethod
    async def _send_error(
        scope: Scope, receive: Receive, send: Send, status_code: int, detail: str
    ) -> None:
        response = JSONResponse({"detail": detail}, status_code=status_code)
        await response(scope, receive, send)
