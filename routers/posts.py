# ============================================================
# 📦 PHẦN 1 — NHẬP THƯ VIỆN (Đồ nghề)
# ============================================================

from datetime import timezone, datetime as dt  # ✅ THÊM
from enum import Enum
import logging
import math
import uuid
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import and_, exists, func, literal, or_
from sqlalchemy.orm import Session

from database import get_db
from dependencies import get_current_userid, get_optional_userid
from models import Post, PostAmen, UserFriend, UserProfile, utc_now
from services.notifications import create_post_notifications
from ycoin.ycoin_service import safe_award_for_postlike
from pydantic import BaseModel

router = APIRouter(prefix="/api", tags=["Posts"])
logger = logging.getLogger(__name__)


# ============================================================
# 📋 PHẦN 2 — ENUM
# ============================================================

class Category(str, Enum):
    PERSONAL_FAMILY = "Personal & Family"
    CHURCH_MINISTRY = "Church & Ministry"
    KINGDOM_PRAYER  = "Kingdom Prayer"
    TRIBE_PRAYER    = "Tribe Prayer"


class Privacy(str, Enum):
    PUBLIC     = "public"
    FAMILY     = "family"
    TRIBE      = "tribe"
    INDIVIDUAL = "individual"


class Event(str, Enum):
    POST    = "post"
    COMMENT = "comment"
    WITNESS = "witness"


# ============================================================
# 📐 PHẦN 3 — SCHEMA
# ============================================================

class PostItem(BaseModel):
    sn: int
    docid: Optional[str]
    userid: str
    content: str
    title: Optional[str]
    datetime: Optional[str]
    uuid: Optional[str]
    parent_docid: Optional[str]
    event: str
    timezone: Optional[str]
    category: Optional[Category]
    privacy: Privacy
    amen_count: int = 0
    amened: bool = False
    witnessed: bool = False
    image_url: Optional[str] = None
    avatar_url: Optional[str] = None
    is_delete: int = 0
    comment_count: int = 0


class PostCreate(BaseModel):
    content: str
    title: Optional[str] = None
    uuid: Optional[str] = None
    category: Category
    privacy: Privacy = Privacy.PUBLIC


class PostUpdate(BaseModel):
    content: Optional[str] = None
    title: Optional[str] = None
    category: Optional[Category] = None
    privacy: Optional[Privacy] = None


class CreatePostResponse(BaseModel):
    status: Literal["success"]
    data: PostItem
    message: str


class UpdatePostResponse(BaseModel):
    status: Literal["success"]
    data: PostItem
    message: str


class PostFilterDescription(BaseModel):
    userid: Optional[str]
    event: Optional[str]
    category: Optional[str]
    privacy: Optional[str]
    parent_docid: Optional[str] = None
    description: str


class PageInfo(BaseModel):
    current_page: int
    total_pages: int
    total_items: int
    per_page: int
    has_next: bool
    has_prev: bool


class PostsPageData(BaseModel):
    posts: List[PostItem]
    pageinfo: PageInfo
    filter: PostFilterDescription


class GetPostsResponse(BaseModel):
    status: Literal["success"]
    data: PostsPageData
    message: str


# ============================================================
# 🟢 API 1 — POST /api/posts (Tạo bài mới)
# ============================================================

@router.post(
    "/posts",
    response_model=CreatePostResponse,
    summary="新增貼文",
    response_description="成功返回新增貼文的內容"
)
def create_post(
    post: PostCreate,
    db: Session = Depends(get_db),
    current_user_id: str = Depends(get_current_userid)
):
    try:
        generated_docid = str(uuid.uuid4())

        db_post = Post(
            docid=generated_docid,
            userid=current_user_id,
            content=post.content,
            title=post.title,
            uuid=post.uuid,
            category=post.category.value,
            privacy=post.privacy.value,
            event=Event.POST.value,
            is_delete=0,
        )
        db.add(db_post)
        db.commit()
        db.refresh(db_post)

        try:
            safe_award_for_postlike(db, post_obj=db_post)
        except Exception:
            pass

        try:
            create_post_notifications(
                db,
                post_docid=db_post.docid,
                author_user_id=current_user_id,
                privacy=db_post.privacy,
            )
        except Exception as exc:
            logger.warning("Failed to create notifications for post %s: %s", db_post.docid, exc)

        return {
            "status": "success",
            "data": db_post.to_dict(),
            "message": "發文成功"
        }

    except HTTPException as e:
        db.rollback()
        raise e

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"發布失敗: {str(e)}")


# ============================================================
# 🟡 API 2 — PUT /api/posts/{docid} (Sửa bài)
# ============================================================

@router.put(
    "/posts/{docid}",
    response_model=UpdatePostResponse,
    summary="編輯貼文"
)
def update_post(
    docid: str,
    post_update: PostUpdate,
    db: Session = Depends(get_db),
    current_user_id: str = Depends(get_current_userid)
):
    try:
        docid = docid.strip()

        db_post = db.query(Post).filter(
            Post.docid == docid,
            Post.event == Event.POST.value,
            or_(Post.is_delete == 0, Post.is_delete == None)
        ).first()

        if not db_post:
            raise HTTPException(status_code=404, detail="找不到此貼文")

        if db_post.userid != current_user_id:
            raise HTTPException(status_code=403, detail="無權限編輯此貼文")

        old_amen_count = db.query(func.count(PostAmen.id)).filter(
            PostAmen.post_docid == docid
        ).scalar() or 0

        old_comment_count = db.query(func.count(Post.sn)).filter(
            Post.parent_docid == docid,
            Post.event == Event.COMMENT.value,
            or_(Post.is_delete == 0, Post.is_delete == None)
        ).scalar() or 0

        logger.info(
            "Editing post %s — amen_count=%d, comment_count=%d",
            docid, old_amen_count, old_comment_count
        )

        # ✅ Lưu hết giá trị cũ TRƯỚC KHI flush (tránh session expire)
        old_content  = db_post.content
        old_title    = db_post.title
        old_uuid     = db_post.uuid
        old_category = db_post.category
        old_privacy  = db_post.privacy
        old_docid    = db_post.docid

        # ✅ Lấy datetime gốc — ưu tiên db_post.datetime trực tiếp
        # Query thêm chỉ khi db_post.datetime bị None
        # ✅ THAY THẾ đoạn lấy old_datetime — luôn lấy từ row ĐẦU TIÊN của docid này
        original_row = db.query(Post).filter(
            Post.docid == docid,
        ).order_by(Post.sn.asc()).first()  # sn nhỏ nhất = bài gốc đầu tiên

        old_datetime = original_row.datetime if (original_row and original_row.datetime) else None

        # Nếu vẫn None (data cũ bị hỏng) → dùng created_at của row gốc
        if old_datetime is None:
            old_datetime = utc_now()

        logger.info("📅 Datetime gốc (sn=%s): %s", 
                    original_row.sn if original_row else "?", old_datetime)


        # --- SOFT DELETE bài cũ ---
        db_post.is_delete = 1
        db.flush()

        # --- TẠO bài mới với CÙNG docid ---
        new_post = Post(
            docid             = old_docid,
            userid            = current_user_id,
            content           = post_update.content  if post_update.content  is not None else old_content,
            title             = post_update.title    if post_update.title    is not None else old_title,
            uuid              = old_uuid,
            category          = post_update.category.value if post_update.category is not None else old_category,
            privacy           = post_update.privacy.value  if post_update.privacy  is not None else old_privacy,
            event             = Event.POST.value,
            is_delete         = 0,
            cached_amen_count = old_amen_count,
            datetime          = old_datetime,  # ✅ luôn có giá trị — không bao giờ None
        )
        db.add(new_post)
        db.commit()
        db.refresh(new_post)

        # ✅ Lấy lại amen_count và comment_count thực tế sau commit
        real_amen_count = db.query(func.count(PostAmen.id)).filter(
            PostAmen.post_docid == old_docid
        ).scalar() or 0

        real_comment_count = db.query(func.count(Post.sn)).filter(
            Post.parent_docid == old_docid,
            Post.event == Event.COMMENT.value,
            or_(Post.is_delete == 0, Post.is_delete == None)
        ).scalar() or 0

        post_dict = new_post.to_dict()
        post_dict["amen_count"]    = real_amen_count
        post_dict["comment_count"] = real_comment_count

        logger.info(
            "✅ Post %s updated — datetime=%s, amen=%d, comments=%d",
            old_docid, old_datetime, real_amen_count, real_comment_count
        )

        return {
            "status": "success",
            "data": post_dict,
            "message": "貼文更新成功"
        }

    except HTTPException as e:
        db.rollback()
        raise e

    except Exception as e:
        db.rollback()
        logger.error("❌ update_post error for %s: %s", docid, str(e))
        raise HTTPException(status_code=500, detail=f"更新失敗: {str(e)}")


# ============================================================
# 🔵 API 3 — GET /api/page (Lấy danh sách bài có phân trang)
# ============================================================

@router.get(
    "/page",
    response_model=GetPostsResponse,
    summary="查詢貼文分頁",
    response_description="成功返回貼文分頁資料"
)
def get_posts(
    userid: Optional[str] = Query(None),
    event: Optional[Event] = Query(None),
    category: Optional[Category] = Query(None),
    privacy: Optional[Privacy] = Query(None),
    parent_docid: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=100),
    db: Session = Depends(get_db),
    viewer_user_id: Optional[str] = Depends(get_optional_userid)
):
    try:
        resolved_viewer_id = viewer_user_id

        viewer_tribe = None
        if resolved_viewer_id:
            viewer_tribe = db.query(UserProfile.tribe).filter(
                UserProfile.user_id == resolved_viewer_id
            ).scalar()

        author_profile_subq = db.query(
            UserProfile.user_id.label("user_id"),
            UserProfile.tribe.label("tribe"),
            UserProfile.avatar_url.label("avatar_url")
        ).subquery()

        base_query = db.query(Post).outerjoin(
            author_profile_subq, Post.userid == author_profile_subq.c.user_id
        )

        if userid is not None:
            base_query = base_query.filter(Post.userid == userid)
        if event is not None:
            base_query = base_query.filter(Post.event == event.value)
        if category is not None:
            base_query = base_query.filter(Post.category == category.value)
        if privacy:
            base_query = base_query.filter(Post.privacy == privacy.value)
        if parent_docid is not None:
            base_query = base_query.filter(Post.parent_docid == parent_docid)

        # ✅ Luôn ẩn bài đã xóa mềm
        base_query = base_query.filter(
            or_(Post.is_delete == 0, Post.is_delete == None)
        )

        # ✅ Visibility check
        if parent_docid is None:
            if resolved_viewer_id:
                visibility_conditions = [
                    Post.privacy == Privacy.PUBLIC.value,
                    Post.userid == resolved_viewer_id
                ]

                friend_exists_clause = exists().where(
                    or_(
                        and_(
                            UserFriend.user_id == resolved_viewer_id,
                            UserFriend.friend_user_id == Post.userid
                        ),
                        and_(
                            UserFriend.user_id == Post.userid,
                            UserFriend.friend_user_id == resolved_viewer_id
                        )
                    )
                )

                if viewer_tribe is not None:
                    visibility_conditions.append(
                        and_(
                            Post.privacy == Privacy.TRIBE.value,
                            author_profile_subq.c.tribe == viewer_tribe
                        )
                    )

                visibility_conditions.append(
                    and_(
                        Post.privacy == Privacy.FAMILY.value,
                        friend_exists_clause
                    )
                )

                base_query = base_query.filter(or_(*visibility_conditions))
                if userid != resolved_viewer_id:
                    base_query = base_query.filter(Post.privacy != Privacy.INDIVIDUAL.value)

            else:
                base_query = base_query.filter(Post.privacy == Privacy.PUBLIC.value)

        # ✅ Subqueries
        viewer_amen_subq = None
        viewer_witness_subq = None
        if resolved_viewer_id:
            viewer_amen_subq = db.query(
                PostAmen.post_docid.label("post_docid"),
                func.count(PostAmen.id).label("amened")
            ).filter(
                PostAmen.userid == resolved_viewer_id
            ).group_by(PostAmen.post_docid).subquery()

            viewer_witness_subq = db.query(
                Post.parent_docid.label("parent_docid"),
                func.count(Post.sn).label("witnessed")
            ).filter(
                Post.event == "witness",
                Post.userid == resolved_viewer_id
            ).group_by(Post.parent_docid).subquery()

        # ✅ Luôn cần dù có login hay không
        amen_count_subq = db.query(
            PostAmen.post_docid.label("post_docid"),
            func.count(PostAmen.id).label("amen_count")
        ).group_by(PostAmen.post_docid).subquery()

        # ✅ Đếm comment thực tế theo docid
        comment_count_subq = db.query(
            Post.parent_docid.label("parent_docid"),
            func.count(Post.sn).label("comment_count")
        ).filter(
            Post.event == Event.COMMENT.value,
            or_(Post.is_delete == 0, Post.is_delete == None)
        ).group_by(Post.parent_docid).subquery()

        enriched_query = base_query

        if viewer_amen_subq is not None:
            enriched_query = enriched_query.outerjoin(
                viewer_amen_subq, Post.docid == viewer_amen_subq.c.post_docid
            ).outerjoin(
                amen_count_subq, Post.docid == amen_count_subq.c.post_docid
            ).add_columns(
                func.coalesce(viewer_amen_subq.c.amened, 0).label("amened"),
                func.coalesce(amen_count_subq.c.amen_count, 0).label("real_amen_count")
            )
        else:
            enriched_query = enriched_query.outerjoin(
                amen_count_subq, Post.docid == amen_count_subq.c.post_docid
            ).add_columns(
                literal(False).label("amened"),
                func.coalesce(amen_count_subq.c.amen_count, 0).label("real_amen_count")
            )

        if viewer_witness_subq is not None:
            enriched_query = enriched_query.outerjoin(
                viewer_witness_subq, Post.docid == viewer_witness_subq.c.parent_docid
            ).add_columns(
                func.coalesce(viewer_witness_subq.c.witnessed, 0).label("witnessed")
            )
        else:
            enriched_query = enriched_query.add_columns(literal(False).label("witnessed"))

        enriched_query = enriched_query.outerjoin(
            comment_count_subq, Post.docid == comment_count_subq.c.parent_docid
        ).add_columns(
            author_profile_subq.c.avatar_url.label("avatar_url"),
            func.coalesce(comment_count_subq.c.comment_count, 0).label("comment_count")
        )

        total_items = base_query.with_entities(func.count()).scalar()
        total_pages = math.ceil(total_items / limit) if total_items > 0 else 1
        offset = (page - 1) * limit

        results = enriched_query.order_by(Post.datetime.desc()).offset(offset).limit(limit).all()

        posts = []
        # ✅ Thứ tự: post → amened → real_amen_count → witnessed → avatar_url → comment_count
        for post, amened_value, real_amen_count, witnessed_value, avatar_url, comment_count_value in results:
            post.avatar_url = avatar_url
            post_dict = post.to_dict()
            post_dict["amen_count"] = real_amen_count
            post_dict["amened"] = bool(amened_value)
            post_dict["witnessed"] = bool(witnessed_value)
            post_dict["comment_count"] = int(comment_count_value)
            posts.append(post_dict)

        filter_description = []
        if event:
            filter_description.append(f"{event.value}")
        if category:
            filter_description.append(f"{category.value}分類")
        if privacy:
            filter_description.append(f"{privacy.value}隱私")

        description = "查詢" + ("所有" if not filter_description else "、".join(filter_description)) + "的貼文"

        return {
            "status": "success",
            "data": {
                "posts": posts,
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
                    "event": event.value if event else None,
                    "category": category.value if category else None,
                    "privacy": privacy.value if privacy else None,
                    "parent_docid": parent_docid,
                    "description": description
                }
            },
            "message": f"成功取得{description}，第 {page} 頁，共 {total_pages} 頁，總計 {total_items} 篇"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查詢失敗: {str(e)}")