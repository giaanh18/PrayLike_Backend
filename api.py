from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session
from sqlalchemy import func, literal, and_, or_, exists
from sqlalchemy.exc import IntegrityError
from ycoin.ycoin_service import safe_award_for_postlike, ensure_amen_granted, remove_amen_grant
from database import get_db
from models import Post, PostAmen, UserProfile, UserFriend
from module.auth import get_current_subject
from pydantic import BaseModel
from typing import List, Literal, Optional
from enum import Enum
import math
import uuid

router = APIRouter(prefix="/api", tags=["Posts"])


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


class UserProfileResult(BaseModel):
    user_id: str
    name: str
    email: Optional[str]
    tribe: Optional[int]


class UserProfileSearchResponse(BaseModel):
    status: Literal["success"]
    data: UserProfileResult
    message: str


class AddFriendRequest(BaseModel):
    requester_user_id: str
    target_user_id: str


class FriendPair(BaseModel):
    user_id: str
    friend_user_id: str


class AddFriendResponse(BaseModel):
    status: Literal["success"]
    data: FriendPair
    message: str


class PostCreate(BaseModel):
    userid: Optional[str] = None
    content: str
    title: Optional[str] = None
    uuid: Optional[str] = None
    category: Category
    privacy: Privacy = Privacy.PUBLIC


class CommentCreate(BaseModel):
    userid: Optional[str] = None
    content: str
    docid: str


class WitnessCreate(BaseModel):
    userid: Optional[str] = None
    content: str
    parent_docid: str


class AmenAction(BaseModel):
    userid: Optional[str] = None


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


class CreatePostResponse(BaseModel):
    status: Literal["success"]
    data: PostItem
    message: str


class TargetPostSummary(BaseModel):
    sn: int
    docid: Optional[str]
    content: str


class CommentResponseData(BaseModel):
    comment: PostItem
    target_post: TargetPostSummary


class CreateCommentResponse(BaseModel):
    status: Literal["success"]
    data: CommentResponseData
    message: str


class WitnessTargetSummary(BaseModel):
    sn: int
    docid: Optional[str]
    content: str
    category: Optional[Category]


class WitnessResponseData(BaseModel):
    witness: PostItem
    target_post: WitnessTargetSummary


class CreateWitnessResponse(BaseModel):
    status: Literal["success"]
    data: WitnessResponseData
    message: str


class PageInfo(BaseModel):
    current_page: int
    total_pages: int
    total_items: int
    per_page: int
    has_next: bool
    has_prev: bool


class PostFilterDescription(BaseModel):
    userid: Optional[str]
    event: Optional[str]
    category: Optional[Category]
    privacy: Optional[Privacy]
    description: str


class PostsPageData(BaseModel):
    posts: List[PostItem]
    pageinfo: PageInfo
    filter: PostFilterDescription


class GetPostsResponse(BaseModel):
    status: Literal["success"]
    data: PostsPageData
    message: str


class WitnessListEntry(PostItem):
    original_post: Optional[PostItem] = None


class WitnessListData(BaseModel):
    witnesses: List[WitnessListEntry]
    pageinfo: PageInfo


class GetWitnessListResponse(BaseModel):
    status: Literal["success"]
    data: WitnessListData
    message: str


def resolve_request_userid(request: Request, db: Session, provided_userid: Optional[str] = None) -> str:
    """Resolve the current user's ID from session/auth; optionally validate provided value."""
    session_user = request.session.get("user") if request and hasattr(request, "session") else None
    resolved_userid = None
    if isinstance(session_user, dict):
        candidate = session_user.get("user_id")
        if isinstance(candidate, str) and candidate.strip():
            resolved_userid = candidate.strip()

    if not resolved_userid:
        try:
            subject = get_current_subject(request)
        except HTTPException:
            subject = None
        if subject:
            profile = db.query(UserProfile).filter(UserProfile.email == subject).one_or_none()
            if profile and profile.user_id:
                resolved_userid = profile.user_id.strip()

    provided = provided_userid.strip() if provided_userid else None
    if resolved_userid and provided and resolved_userid != provided:
        raise HTTPException(status_code=403, detail="使用者身份不一致")

    if not resolved_userid:
        resolved_userid = provided

    if not resolved_userid:
        raise HTTPException(status_code=401, detail="未登入")

    return resolved_userid


@router.get(
    "/users/search",
    response_model=UserProfileSearchResponse,
    summary="透過 user_id 查詢使用者",
    response_description="找到使用者回傳基本資料"
)
def search_user_by_id(user_id: str = Query(..., description="要查詢的 user_id"), db: Session = Depends(get_db)):
    """依 user_id 查詢使用者資料"""
    lookup_id = user_id.strip()
    if not lookup_id:
        raise HTTPException(status_code=400, detail="user_id 不可為空")

    profile = db.query(UserProfile).filter(UserProfile.user_id == lookup_id).first()
    if not profile:
        raise HTTPException(status_code=404, detail=f"找不到 user_id {lookup_id} 的使用者")

    return {
        "status": "success",
        "data": {
            "user_id": profile.user_id,
            "name": profile.name,
            "email": profile.email,
            "tribe": profile.tribe
        },
        "message": f"找到使用者 {lookup_id}"
    }


@router.post(
    "/friends",
    response_model=AddFriendResponse,
    summary="加家人(好友)",
    response_description="成功建立好友關係"
)
def add_friend(payload: AddFriendRequest, db: Session = Depends(get_db)):
    """建立互為家人/好友的關係"""
    requester = payload.requester_user_id.strip()
    target = payload.target_user_id.strip()

    if not requester or not target:
        raise HTTPException(status_code=400, detail="requester_user_id 和 target_user_id 皆不可為空")
    if requester == target:
        raise HTTPException(status_code=400, detail="不能將自己加入家人")

    profiles = db.query(UserProfile).filter(UserProfile.user_id.in_([requester, target])).all()
    found_ids = {profile.user_id for profile in profiles}
    missing = [uid for uid in [requester, target] if uid not in found_ids]
    if missing:
        raise HTTPException(status_code=404, detail=f"找不到 user_id: {', '.join(missing)}")

    user_a, user_b = sorted([requester, target])
    existing = db.query(UserFriend).filter(
        UserFriend.user_id == user_a,
        UserFriend.friend_user_id == user_b
    ).first()

    if existing:
        message = "已經是好友"
        pair_data = existing.to_dict()
    else:
        friend = UserFriend(user_id=user_a, friend_user_id=user_b)
        try:
            db.add(friend)
            db.commit()
            db.refresh(friend)
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"建立好友關係失敗: {str(exc)}")
        pair_data = friend.to_dict()
        message = "成功加為家人/好友"

    return {
        "status": "success",
        "data": {
            "user_id": pair_data["user_id"],
            "friend_user_id": pair_data["friend_user_id"]
        },
        "message": message
    }


@router.post(
    "/posts",
    response_model=CreatePostResponse,
    summary="新增貼文",
    response_description="成功返回新增貼文的內容"
)
def create_post(post: PostCreate, request: Request, db: Session = Depends(get_db)):
    """上傳貼文"""
    try:
        resolved_userid = resolve_request_userid(request, db, post.userid)
        # 手動生成 docid
        generated_docid = str(uuid.uuid4())

        db_post = Post(
            docid=generated_docid,  # 手動設定 docid
            userid=resolved_userid,
            content=post.content,
            title=post.title,
            uuid=post.uuid,  # 可選的 uuid，可能是 None
            category=post.category.value,
            privacy=post.privacy.value,
            event="post",
        )
        db.add(db_post)
        db.commit()
        db.refresh(db_post)
        try:
            safe_award_for_postlike(db, post_obj=db_post)
        except Exception:
            pass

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


@router.post(
    "/comment",
    response_model=CreateCommentResponse,
    summary="新增留言",
    response_description="成功返回留言和目標貼文摘要"
)
def create_comment(comment: CommentCreate, request: Request, db: Session = Depends(get_db)):
    """新增留言"""
    try:
        resolved_userid = resolve_request_userid(request, db, comment.userid)
        docid = comment.docid.strip()
        if not docid:
            raise HTTPException(status_code=400, detail="docid 不可為空")

        # 找到要留言的原貼文（使用 docid 和 event 欄位）
        target_post = db.query(Post).filter(
            Post.docid == docid,
            Post.event.in_(["post", "witness"])  # 確保是貼文
        ).first()

        if not target_post:
            raise HTTPException(
                status_code=404,
                detail=f"找不到 docid {docid} 的貼文"
            )

        # 建立留言記錄
        db_comment = Post(
            docid=None,  # 設為 None，因為留言不應該有 docid
            userid=resolved_userid,
            content=comment.content,
            parent_docid=target_post.docid,  # 指向原貼文的 docid
            category=target_post.category,
            privacy=target_post.privacy,
            event="comment"  # 設定為 "comment" 事件
        )

        db.add(db_comment)
        db.commit()
        db.refresh(db_comment)
        try:
            safe_award_for_postlike(db, post_obj=db_comment)
        except Exception:
            pass

        return {
            "status": "success",
            "data": {
                "comment": db_comment.to_dict(),
                "target_post": {
                    "sn": target_post.sn,
                    "docid": target_post.docid,
                    "content": target_post.content[:50] + "..." if len(
                        target_post.content) > 50 else target_post.content
                }
            },
            "message": f"成功對貼文 {docid} 留言"
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"留言失敗: {str(e)}")


@router.post(
    "/posts/{docid}/amen",
    summary="Amen 或收回 Amen",
    response_description="成功返回 Amen 結果"
)
def amen_post(docid: str, payload: AmenAction, request: Request, db: Session = Depends(get_db)):
    """對指定貼文進行 Amen，若已 Amen 則改為收回"""
    docid = docid.strip() if docid else docid
    if not docid:
        raise HTTPException(status_code=400, detail="docid 不可為空")

    resolved_userid = resolve_request_userid(request, db, payload.userid)

    target_post = db.query(Post).filter(
        Post.docid == docid,
        Post.event.in_(["post", "witness"])
    ).first()

    if not target_post:
        raise HTTPException(status_code=404, detail=f"找不到 docid {docid} 的貼文")

    # 嘗試先刪除既有 Amen，若有則視為收回操作
    deleted = db.query(PostAmen).filter(
        PostAmen.post_docid == docid,
        PostAmen.userid == resolved_userid
    ).delete(synchronize_session=False)

    if deleted:
        try:
            db.commit()
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"收回 Amen 失敗: {str(exc)}")
        try:
            remove_amen_grant(db, user_id=resolved_userid, post_docid=docid)
        except Exception:
            # 不讓 Y 幣錯誤影響主流程
            pass

        amened = False
        message = "已收回 Amen"
    else:
        amen = PostAmen(post_docid=docid, userid=resolved_userid)
        try:
            db.add(amen)
            db.commit()
            db.refresh(amen)
        except IntegrityError:
            db.rollback()
            # 競爭情況下再確認是否已存在 Amen
            existing = db.query(PostAmen).filter(
                PostAmen.post_docid == docid,
                PostAmen.userid == resolved_userid
            ).first()
            if not existing:
                raise HTTPException(status_code=500, detail="Amen 建立失敗")
            amened = True
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"Amen 失敗: {str(exc)}")
        else:
            amened = True
        try:
            ensure_amen_granted(db, user_id=resolved_userid, post_docid=docid)
        except Exception:
            # 不讓 Y 幣錯誤影響主流程
            pass

        message = "Amen 成功" if amened else "已收回 Amen"

    amen_count = db.query(func.count(PostAmen.id)).filter(PostAmen.post_docid == docid).scalar() or 0

    return {
        "status": "success",
        "data": {
            "post_docid": docid,
            "userid": resolved_userid,
            "amen_count": amen_count,
            "amened": amened
        },
        "message": message
    }


@router.get(
    "/page",
    response_model=GetPostsResponse,
    summary="查詢貼文分頁",
    response_description="成功返回貼文分頁資料"
)
def get_posts(
        userid: Optional[str] = Query(None, description="指定用戶ID，不填則查詢所有用戶"),
        event: Optional[str] = Query(None, description="事件類型"),
        category: Optional[Category] = Query(None, description="貼文分類"),  # 新增分類參數
        viewer_userid: Optional[str] = Query(None, description="查看貼文的使用者，用於判斷是否已 Amen，若未提供將嘗試從 session/token 取得"),
        privacy: Optional[Privacy] = Query(None, description="隱私權設定"),
        page: int = Query(1, ge=1, description="頁碼"),
        limit: int = Query(10, ge=1, le=100, description="每頁筆數"),
        request: Request = None,
        db: Session = Depends(get_db)
):
    """
    分頁API，支援根據事件類型和分類篩選
    """
    try:
        resolved_viewer_id = viewer_userid
        session_user = request.session.get("user") if request and hasattr(request, "session") else None
        if not resolved_viewer_id and isinstance(session_user, dict):
            session_uid = session_user.get("user_id")
            if session_uid:
                resolved_viewer_id = session_uid

        if not resolved_viewer_id:
            try:
                subject = get_current_subject(request)
            except HTTPException:
                subject = None
            if subject:
                profile = db.query(UserProfile).filter(UserProfile.email == subject).one_or_none()
                if profile and profile.user_id:
                    resolved_viewer_id = profile.user_id

        viewer_tribe = None
        if resolved_viewer_id:
            viewer_tribe = db.query(UserProfile.tribe).filter(
                UserProfile.user_id == resolved_viewer_id
            ).scalar()

        author_profile_subq = db.query(
            UserProfile.user_id.label("user_id"),
            UserProfile.tribe.label("tribe")
        ).subquery()

        base_query = db.query(Post).outerjoin(
            author_profile_subq, Post.userid == author_profile_subq.c.user_id
        )

        # 如果指定用戶ID，則過濾特定用戶
        if userid is not None:
            base_query = base_query.filter(Post.userid == userid)

        # 如果指定事件類型，則過濾事件
        if event is not None:
            base_query = base_query.filter(Post.event == event)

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

        amen_count_subq = db.query(
            PostAmen.post_docid.label("post_docid"),
            func.count(PostAmen.id).label("amen_count")
        ).group_by(PostAmen.post_docid).subquery()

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
        enriched_query = enriched_query.outerjoin(
            amen_count_subq, Post.docid == amen_count_subq.c.post_docid
        ).add_columns(func.coalesce(amen_count_subq.c.amen_count, 0).label("amen_count"))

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

        # 計算總數和分頁
        total_items = base_query.count()
        total_pages = math.ceil(total_items / limit) if total_items > 0 else 1
        offset = (page - 1) * limit

        # 查詢分頁資料（按時間降序排列）
        results = enriched_query.order_by(Post.datetime.desc()).offset(offset).limit(limit).all()
        posts = []
        for post, amen_count, amened_value, witnessed_value in results:
            post_dict = post.to_dict()
            post_dict["amen_count"] = amen_count or 0
            post_dict["amened"] = bool(amened_value)
            post_dict["witnessed"] = bool(witnessed_value)
            posts.append(post_dict)

        filter_description = []
        if event:
            filter_description.append(f"{event}")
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
                    "event": event,
                    "category": category.value if category else None,
                    "privacy": privacy.value if privacy else None,
                    "description": description
                }
            },
            "message": f"成功取得{description}，第 {page} 頁，共 {total_pages} 頁，總計 {total_items} 篇"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"查詢失敗: {str(e)}")


@router.post(
    "/witness",
    response_model=CreateWitnessResponse,
    summary="新增見證",
    response_description="成功返回見證和原貼文摘要"
)
def create_witness(witness: WitnessCreate, request: Request, db: Session = Depends(get_db)):
    """新增見證"""
    try:
        resolved_userid = resolve_request_userid(request, db, witness.userid)
        # 要見證的原貼文
        target_post = db.query(Post).filter(
            Post.docid == witness.parent_docid,
        ).first()

        if not target_post:
            raise HTTPException(
                status_code=404,
                detail=f"找不到 docid {witness.parent_docid} 的貼文"
            )

        # 見證記錄
        db_witness = Post(
            docid=str(uuid.uuid4()),
            userid=resolved_userid,
            content=witness.content,
            parent_docid=witness.parent_docid,  # 原貼文的 docid
            event="witness",
            category=target_post.category,
            privacy=target_post.privacy
        )

        db.add(db_witness)
        db.commit()
        db.refresh(db_witness)
        try:
            safe_award_for_postlike(db, post_obj=db_witness)
        except Exception:
            pass

        return {
            "status": "success",
            "data": {
                "witness": db_witness.to_dict(),
                "target_post": {
                    "sn": target_post.sn,
                    "docid": target_post.docid,
                    "content": target_post.content,
                    "category": target_post.category
                }
            },
            "message": "成功對貼文添加見證"
        }

    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"添加見證失敗: {str(e)}")


@router.get(
    "/witness-list",
    response_model=GetWitnessListResponse,
    summary="查詢見證列表",
    response_description="成功返回見證列表"
)
def get_witness_list(
        page: int = Query(1, ge=1, description="頁碼"),
        limit: int = Query(10, ge=1, le=100, description="每頁筆數"),
        db: Session = Depends(get_db)
):
    """獲取見證列表"""
    try:
        # 查詢event為witness的記錄
        base_query = db.query(Post).filter(Post.event == "witness")
        total_items = base_query.count()
        total_pages = math.ceil(total_items / limit) if total_items > 0 else 1
        offset = (page - 1) * limit
        witnesses = base_query.order_by(Post.datetime.desc()).offset(offset).limit(limit).all()

        # 見證對應的原貼文信息
        result = []
        for witness in witnesses:
            witness_dict = witness.to_dict()
            # 原貼文
            if witness.parent_docid:
                original_post = db.query(Post).filter(
                    Post.docid == witness.parent_docid
                ).first()
                if original_post:
                    witness_dict["original_post"] = original_post.to_dict()
            result.append(witness_dict)

        return {
            "status": "success",
            "data": {
                "witnesses": result,
                "pageinfo": {
                    "current_page": page,
                    "total_pages": total_pages,
                    "total_items": total_items,
                    "per_page": limit,
                    "has_next": page < total_pages,
                    "has_prev": page > 1
                }
            },
            "message": f"成功獲取見證列表，第 {page} 頁，共 {total_pages} 頁，總計 {total_items} 篇見證"
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"獲取見證列表失敗: {str(e)}")
