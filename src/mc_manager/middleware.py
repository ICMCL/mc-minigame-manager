import re
from collections.abc import Awaitable, Callable, Sequence

from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send


class RequestBodyTooLarge(Exception):
    pass


class RequestSizeLimitMiddleware:
    """Reject oversized uploads while ASGI is still receiving the request body."""

    def __init__(
        self,
        app: Callable[[Scope, Receive, Send], Awaitable[None]],
        *,
        max_bytes: int,
        path: str = "/api/maps",
        route_limits: Sequence[tuple[str, str | re.Pattern[str], int]] | None = None,
    ) -> None:
        self.app = app
        self.max_bytes = max_bytes
        self.path = path
        self.route_limits = (
            list(route_limits) if route_limits is not None else [("POST", path, max_bytes)]
        )

    def _matched_limit(self, method: str, request_path: str) -> int | None:
        for route_method, pattern, limit in self.route_limits:
            if method != route_method:
                continue
            if isinstance(pattern, str):
                if request_path == pattern:
                    return limit
            elif pattern.fullmatch(request_path):
                return limit
        return None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self._matched_limit(scope["method"], scope["path"])
        if limit is None:
            await self.app(scope, receive, send)
            return

        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        content_length = headers.get(b"content-length")
        if content_length is not None:
            try:
                if int(content_length) > limit:
                    await self._reject(scope, receive, send)
                    return
            except ValueError:
                pass

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise RequestBodyTooLarge
            return message

        async def tracked_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracked_send)
        except RequestBodyTooLarge:
            if response_started:
                raise
            await self._reject(scope, receive, send)

    @staticmethod
    async def _reject(scope: Scope, receive: Receive, send: Send) -> None:
        response = JSONResponse(
            status_code=413,
            content={
                "error": {
                    "code": "upload_too_large",
                    "message": "上传请求超过大小限制",
                    "details": {},
                }
            },
        )
        await response(scope, receive, send)
