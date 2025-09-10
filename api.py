from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from database import get_db
from models import Post
from pydantic import BaseModel
from typing import Optional
import math
import uuid
router = APIRouter(prefix="/api")
class PostCreate(BaseModel):
    userid: str
    content: str
    uuid: Optional[str] = None
class CommentCreate(BaseModel):
    userid: str
    content: str
    sn: int  
@router.post("/posts")
def create_post(post: PostCreate, db: Session = Depends(get_db)):
    """上傳貼文"""
    try:
        # 手動生成 docid
        generated_docid = str(uuid.uuid4())
        
        db_post = Post(
            docid=generated_docid,  # 手動設定 docid
            userid=post.userid,
            content=post.content,
            uuid=post.uuid,  # 可選的 uuid，可能是 None
            event="post"
        )
        db.add(db_post)
        db.commit()
        db.refresh(db_post)

        return {
            "status": "success",
            "data": db_post.to_dict(),
            "message": "發文成功"
        }
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"發布失敗: {str(e)}")
@router.post("/comment")
def create_comment(comment: CommentCreate, db: Session = Depends(get_db)):
    """新增留言"""
    try:
        # 找到要留言的原貼文（使用 SN 和 event 欄位）
        target_post = db.query(Post).filter(
            Post.sn == comment.sn,
            Post.event == "post"  # 確保是貼文
        ).first()
        
        if not target_post:
            raise HTTPException(
                status_code=404, 
                detail=f"找不到 SN {comment.sn} 的貼文"
            )
        
        # 建立留言記錄
        db_comment = Post(
            docid=None,  # 設為 None，因為留言不應該有 docid
            userid=comment.userid,
            content=comment.content,
            parent_docid=target_post.docid,  # 指向原貼文的 docid
            event="comment"  # 設定為 "comment" 事件
        )
        
        db.add(db_comment)
        db.commit()
        db.refresh(db_comment)
        
        return {
            "status": "success",
            "data": {
                "comment": db_comment.to_dict(),
                "target_post": {
                    "sn": target_post.sn,
                    "docid": target_post.docid,
                    "content": target_post.content[:50] + "..." if len(target_post.content) > 50 else target_post.content
                }
            },
            "message": f"成功對貼文 #{comment.sn} 留言"
        }
        
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"留言失敗: {str(e)}")
@router.get("/page")
def get_posts(
    userid: Optional[str] = Query(None, description="指定用戶ID，不填則查詢所有用戶"),
    event: Optional[str] = Query(None, description="事件類型"),
    page: int = Query(1, ge=1, description="頁碼"),
    limit: int = Query(10, ge=1, le=100, description="每頁筆數"),
    db: Session = Depends(get_db)
):
    """
    分頁API，支援根據事件類型篩選
    """
    try:
        base_query = db.query(Post)
        
        # 如果指定用戶ID，則過濾特定用戶
        if userid is not None:
            base_query = base_query.filter(Post.userid == userid)
        
        # 如果指定事件類型，則過濾事件
        if event is not None:
            base_query = base_query.filter(Post.event == event)
        
        # 計算總數和分頁
        total_items = base_query.count()
        total_pages = math.ceil(total_items / limit) if total_items > 0 else 1
        offset = (page - 1) * limit
        
        # 查詢分頁資料（按時間降序排列）
        posts = base_query.order_by(Post.datetime.desc()).offset(offset).limit(limit).all()
        
        return {
            "status": "success",
            "data": {
                "posts": [post.to_dict() for post in posts],
                "pageinfo": {
                    "current_page": page,
                    "total_pages": total_pages,
                    "total_items": total_items,
                    "per_page": limit,
                    "has_next": page < total_pages,
                    "has_prev": page > 1
                },
                "filter": {
                    "userid": userid,
                    "event": event,
                    "description": f"查詢{event if event else '所有事件'}的貼文"
                }
            },
            "message": f"成功取得{event if event else '所有事件'}的貼文，第 {page} 頁，共 {total_pages} 頁，總計 {total_items} 篇"
        }
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查詢失敗: {str(e)}")
