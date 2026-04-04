# core/middleware.py
import time
import uuid
import structlog
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

logger = structlog.get_logger("audit")

class AuditLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        structlog.contextvars.clear_contextvars()
        trace_id = str(uuid.uuid4())

        # 讀取 Flutter 透過 React 傳來的設備資訊 Header
        client_os = request.headers.get("x-client-os", "Unknown")
        os_version = request.headers.get("x-os-version", "Unknown")
        app_version = request.headers.get("x-app-version", "Unknown")

        structlog.contextvars.bind_contextvars(
            trace_id=trace_id,
            client_os=client_os,
            os_version=os_version,
            app_version=app_version,
            path=request.url.path,
            method=request.method,
        )

        start_time = time.time()
        try:
            response = await call_next(request)
            latency_ms = round((time.time() - start_time) * 1000, 2)
            user_id = getattr(request.state, "user_id", "unauthenticated")

            logger.info(
                "api_request_completed",
                is_success=response.status_code < 400,
                http_status=response.status_code,
                latency_ms=latency_ms,
                user_id=user_id,
                action=request.url.path.strip("/").replace("/", "_")
            )
            response.headers["X-Trace-Id"] = trace_id
            return response

        except Exception as e:
            latency_ms = round((time.time() - start_time) * 1000, 2)
            user_id = getattr(request.state, "user_id", "unauthenticated")
            
            logger.error(
                "api_request_failed",
                is_success=False,
                http_status=500,
                latency_ms=latency_ms,
                user_id=user_id,
                error_detail=str(e),
                action=request.url.path.strip("/").replace("/", "_"),
                exc_info=True
            )
            raise