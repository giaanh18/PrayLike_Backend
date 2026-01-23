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
from models import Post, PostAmen, UserFriend, UserProfile
from services.notifications import create_post_notifications
from ycoin.ycoin_service import safe_award_for_postlike
from pydantic import BaseModel

router = APIRouter(prefix="/api", tags=["Posts"])
logger = logging.getLogger(__name__)


class Category(str, Enum):
    PERSONAL_FAMILY = "Personal & Family"
    CHURCH_MINISTRY = "Church & Ministry"
    KINGDOM_PRAYER = "Kingdom Prayer"
    TRIBE_PRAYER = "Tribe Prayer"


class Privacy(str, Enum):
    PUBLIC = "public"
    FAMILY = "family"
    TRIBE = "tribe"
    INDIVIDUAL = "individual"


class Event(str, Enum):
    POST = "post"
    COMMENT = "comment"
    WITNESS = "witness"


class PostCreate(BaseModel):
    content: str
    title: Optional[str] = None
    uuid: Optional[str] = None
    category: Category
    privacy: Privacy = Privacy.PUBLIC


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


class CreatePostResponse(BaseModel):
    status: Literal["success"]
    data: PostItem
    message: str


class PostFilterDescription(BaseModel):
    userid: Optional[str]
    event: Optional[str]
    category: Optional[str]
    privacy: Optional[str]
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
    """上傳貼文"""
    try:
        generated_docid = str(uuid.uuid4())

        db_post = Post(
            docid=generated_docid,  # 手動設定 docid
            userid=current_user_id,
            content=post.content,
            title=post.title,
            uuid=post.uuid,  # 可選的 uuid，可能是 None
            category=post.category.value,
            privacy=post.privacy.value,
            event=Event.POST.value,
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
        except Exception as exc:  # noqa: PERF203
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


@router.get(
    "/page",
    response_model=GetPostsResponse,
    summary="查詢貼文分頁",
    response_description="成功返回貼文分頁資料"
)
def get_posts(
        userid: Optional[str] = Query(None, description="指定用戶ID，不填則查詢所有用戶"),
        event: Optional[Event] = Query(None, description="事件類型"),
        category: Optional[Category] = Query(None, description="貼文分類"),  # 新增分類參數
        privacy: Optional[Privacy] = Query(None, description="隱私權設定"),
        page: int = Query(1, ge=1, description="頁碼"),
        limit: int = Query(10, ge=1, le=100, description="每頁筆數"),
        db: Session = Depends(get_db),
        viewer_user_id: Optional[str] = Depends(get_optional_userid)
):
    """
    分頁API，支援根據事件類型和分類篩選
    """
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

        # 如果指定用戶ID，則過濾特定用戶
        if userid is not None:
            base_query = base_query.filter(Post.userid == userid)

        # 如果指定事件類型，則過濾事件
        if event is not None:
            base_query = base_query.filter(Post.event == event.value)

        # 如果指定分類，則過濾分類
        if category is not None:
            base_query = base_query.filter(Post.category == category.value)

        if privacy:
            base_query = base_query.filter(Post.privacy == privacy.value)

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
        else:
            base_query = base_query.filter(Post.privacy == Privacy.PUBLIC.value)

        viewer_amen_subq = None
        viewer_witness_subq = None
        if resolved_viewer_id:
            viewer_amen_subq = db.query(
                PostAmen.post_docid.label("post_docid"),
                func.count(PostAmen.id).label("amened")
            ).filter(PostAmen.userid == resolved_viewer_id).group_by(PostAmen.post_docid).subquery()
            viewer_witness_subq = db.query(
                Post.parent_docid.label("parent_docid"),
                func.count(Post.sn).label("witnessed")
            ).filter(
                Post.event == "witness",
                Post.userid == resolved_viewer_id
            ).group_by(Post.parent_docid).subquery()

        enriched_query = base_query

        if viewer_amen_subq is not None:
            enriched_query = enriched_query.outerjoin(
                viewer_amen_subq, Post.docid == viewer_amen_subq.c.post_docid
            ).add_columns(func.coalesce(viewer_amen_subq.c.amened, 0).label("amened"))
        else:
            enriched_query = enriched_query.add_columns(literal(False).label("amened"))

        if viewer_witness_subq is not None:
            enriched_query = enriched_query.outerjoin(
                viewer_witness_subq, Post.docid == viewer_witness_subq.c.parent_docid
            ).add_columns(func.coalesce(viewer_witness_subq.c.witnessed, 0).label("witnessed"))
        else:
            enriched_query = enriched_query.add_columns(literal(False).label("witnessed"))
        enriched_query = enriched_query.add_columns(author_profile_subq.c.avatar_url.label("avatar_url"))

        # 計算總數和分頁
        total_items = base_query.count()
        total_pages = math.ceil(total_items / limit) if total_items > 0 else 1
        offset = (page - 1) * limit

        # 查詢分頁資料（按時間降序排列）
        results = enriched_query.order_by(Post.datetime.desc()).offset(offset).limit(limit).all()
        posts = []
        for post, amened_value, witnessed_value, avatar_url in results:
            post.avatar_url = avatar_url
            post_dict = post.to_dict()
            post_dict["amen_count"] = getattr(post, "cached_amen_count", post_dict.get("amen_count", 0))
            post_dict["amened"] = bool(amened_value)
            post_dict["witnessed"] = bool(witnessed_value)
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
                    "description": description
                }
            },
            "message": f"成功取得{description}，第 {page} 頁，共 {total_pages} 頁，總計 {total_items} 篇"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查詢失敗: {str(e)}")
