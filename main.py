import json
import logging
import os

from fastapi import FastAPI
from database import create_tables
import uvicorn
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


def parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def parse_allowed_origins(raw_origins: str | None) -> list[str]:
    """
    Parse CORS_ALLOWED_ORIGINS from env; accepts JSON lists or comma-separated strings.
    Falls back to DEFAULT_ALLOWED_ORIGINS when input is empty or invalid.
    """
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

    if not origins:
        logging.warning(
            "CORS_ALLOWED_ORIGINS is empty or invalid; using default allowed origins."
        )
        return DEFAULT_ALLOWED_ORIGINS

    return origins

# 允許的前端來源（逗號分隔），避免使用 * 搭配 credentials
allowed_origins = parse_allowed_origins(os.getenv("CORS_ALLOWED_ORIGINS"))
allow_credentials = parse_bool(os.getenv("CORS_ALLOW_CREDENTIALS"), True)

if "*" in allowed_origins and allow_credentials:
    raise ValueError(
        "Invalid CORS configuration: allow_credentials=True cannot be used with '*' in allow_origins."
    )

# 建立資料表
create_tables()
app = FastAPI(
    title="CMS API",
    version="1.0.0",
    description="CMS"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"]
)

# 靜態檔案：提供 uploads 目錄給前端讀取圖片
uploads_dir = os.path.join(os.path.dirname(__file__), "uploads")
if not os.path.exists(uploads_dir):
    os.makedirs(uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=uploads_dir), name="uploads")

# 包含 API 路由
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
