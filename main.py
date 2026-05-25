import json
import logging
import os
import asyncio
import psutil
import uvicorn
import structlog

from contextlib import asynccontextmanager
from core.logger import setup_logger, log
from core.middleware import AuditLogMiddleware
from fastapi import FastAPI
from database import create_tables
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from ycoin.ycoin_router import router as ycoin_router
from routers.auth import register_auth
from module.friend import router as friend_router
from routers.interactions import router as interactions_router
from routers.activities import router as activities_router
from routers.notifications import router as notifications_router
from routers.posts import router as posts_router
from routers.ai import router as ai_router

DEFAULT_ALLOWED_ORIGINS = ["https://pray.yalinelena.church"]

# --- 工具函式 ---
def parse_bool(value: str | None, default: bool) -> bool:
    if value is None: return default
    return value.strip().lower() in {"1", "true", "yes", "on"}

def parse_allowed_origins(raw_origins: str | None) -> list[str]:
    if raw_origins is None or not raw_origins.strip():
        return DEFAULT_ALLOWED_ORIGINS
    origins: list[str] = []
    try:
        loaded = json.loads(raw_origins)
        if isinstance(loaded, list):
            origins = [str(origin).strip() for origin in loaded if str(origin).strip()]
    except json.JSONDecodeError:
        pass
    if not origins:
        origins = [origin.strip() for origin in raw_origins.split(",") if origin.strip()]
    return origins if origins else DEFAULT_ALLOWED_ORIGINS

# --- 背景任務與生命週期 ---
async def heartbeat_task():
    """每 60 秒發送一次帶有系統資源資訊的心跳日誌"""
    psutil.cpu_percent(interval=None) 
    while True:
        try:
            log.info(
                "system_heartbeat", 
                status="healthy", 
                cpu_percent=psutil.cpu_percent(interval=None),
                memory_percent=psutil.virtual_memory().percent,
                disk_percent=psutil.disk_usage('/').percent,
                message="PrayLike API Service is running"
            )
        except Exception as e:
            print(f"Heartbeat failed: {e}")
        await asyncio.sleep(60)

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 啟動時
    log.info(
        "system_boot", 
        version="1.0.0",
        environment="production", 
        message="PrayLike API Service Booting Up..."
    )
    bg_heartbeat = asyncio.create_task(heartbeat_task())
    yield
    # 關閉時
    log.info("system_shutdown", message="Service is shutting down")
    bg_heartbeat.cancel()

# --- 1. 初始化 Logger (最優先) ---
setup_logger()

# --- 2. 建立資料表 ---
create_tables()

# --- 3. 初始化 FastAPI (僅宣告一次，帶入 lifespan) ---
app = FastAPI(
    title="CMS API",
    version="1.0.0",
    description="CMS",
    lifespan=lifespan
)
# --- THÊM ĐOẠN NÀY VÀO ĐÂY ---
from fastapi.responses import JSONResponse
import traceback

@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    # In toàn bộ chi tiết lỗi ra màn hình terminal PM2
    traceback.print_exc() 
    return JSONResponse(
        status_code=500,
        content={"message": "Internal Server Error", "detail": str(exc)},
    )

# --- 4. 註冊 Middleware (注意順序：AuditLog 建議放在最外層) ---
# 先加 AuditLogMiddleware 捕捉最原始的請求
app.add_middleware(AuditLogMiddleware)

# CORS 設定
allowed_origins = parse_allowed_origins(os.getenv("CORS_ALLOWED_ORIGINS"))
allow_credentials = parse_bool(os.getenv("CORS_ALLOW_CREDENTIALS"), True)

if "*" in allowed_origins and allow_credentials:
    raise ValueError("Invalid CORS configuration: allow_credentials=True cannot be used with '*' in allow_origins.")

app.add_middleware(
CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"]
)

# --- 5. 靜態檔案與路由 ---
uploads_dir = os.path.join(os.path.dirname(__file__), "uploads")
if not os.path.exists(uploads_dir):
    os.makedirs(uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")

app.include_router(posts_router)
app.include_router(interactions_router)
app.include_router(ycoin_router)
app.include_router(friend_router)
app.include_router(activities_router)
app.include_router(notifications_router)
app.include_router(ai_router)
register_auth(app)

@app.get("/")
def read_root():
    return {
        "message": "貼文系統API啟動",
        "version": "1.0.0",
        "endpoints": {
            "上傳貼文": "POST /api/posts",
            "取得貼文列表": "GET /api/pages",
            "分頁查詢": "GET /api/pages?page=1&limit=10"
        }
    }

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8080)