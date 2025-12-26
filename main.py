import os

from fastapi import FastAPI
from database import create_tables
import uvicorn
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from ycoin.ycoin_router import router as ycoin_router
from module.auth import register_auth
from module.friend import router as friend_router
from routers.interactions import router as interactions_router
from routers.activities import router as activities_router
from routers.posts import router as posts_router
from routers.ai import router as ai_router

# 允許的前端來源（逗號分隔），避免使用 * 搭配 credentials
allowed_origins = os.getenv(
    "CORS_ALLOWED_ORIGINS",
    "https://pray.yalinelena.church",
).split(",")
allowed_origins = [origin.strip() for origin in allowed_origins if origin.strip()]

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
    allow_credentials=True,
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
