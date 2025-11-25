from datetime import datetime
from enum import Enum
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_db
from models import FriendInvitation, UserFriend, UserProfile
from module.auth import get_current_subject
from pydantic import BaseModel

router = APIRouter(prefix="/api", tags=["Friends"])


class InvitationStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    DECLINED = "declined"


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


class FriendInvitationItem(BaseModel):
    id: int
    requester_user_id: str
    target_user_id: str
    status: InvitationStatus
    message: Optional[str]
    created_at: Optional[str]
    responded_at: Optional[str]


class InviteFriendRequest(BaseModel):
    target_user_id: str
    message: Optional[str] = None


class InviteFriendData(BaseModel):
    invitation: Optional[FriendInvitationItem]
    already_friends: bool = False
    auto_accepted: bool = False


class InviteFriendResponse(BaseModel):
    status: Literal["success"]
    data: InviteFriendData
    message: str


class PendingInvitesData(BaseModel):
    incoming: List[FriendInvitationItem]
    outgoing: List[FriendInvitationItem]


class PendingInvitesResponse(BaseModel):
    status: Literal["success"]
    data: PendingInvitesData
    message: str


class RespondInviteRequest(BaseModel):
    accept: bool


class RespondInviteResponse(BaseModel):
    status: Literal["success"]
    data: FriendInvitationItem
    message: str


def resolve_request_userid(request: Request, db: Session, provided_userid: Optional[str] = None) -> str:
    """Resolve current user id from session or token; validate provided value."""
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


def _create_friendship(db: Session, user_a: str, user_b: str) -> None:
    sorted_pair = sorted([user_a, user_b])
    existing = db.query(UserFriend).filter(
        UserFriend.user_id == sorted_pair[0],
        UserFriend.friend_user_id == sorted_pair[1]
    ).first()
    if existing:
        return
    friend = UserFriend(user_id=sorted_pair[0], friend_user_id=sorted_pair[1])
    db.add(friend)


def _sanitize_message(msg: Optional[str]) -> Optional[str]:
    if msg is None:
        return None
    trimmed = msg.strip()
    return trimmed if trimmed else None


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
    "/friends/invite",
    response_model=InviteFriendResponse,
    summary="送出好友邀請",
    response_description="建立好友邀請或自動接受"
)
def invite_friend(payload: InviteFriendRequest, request: Request, db: Session = Depends(get_db)):
    requester = resolve_request_userid(request, db, None)
    target = payload.target_user_id.strip() if payload.target_user_id else ""
    if not target:
        raise HTTPException(status_code=400, detail="target_user_id 不可為空")
    if requester == target:
        raise HTTPException(status_code=400, detail="不能邀請自己")

    profiles = db.query(UserProfile).filter(UserProfile.user_id.in_([requester, target])).all()
    found_ids = {profile.user_id for profile in profiles}
    missing = [uid for uid in [requester, target] if uid not in found_ids]
    if missing:
        raise HTTPException(status_code=404, detail=f"找不到 user_id: {', '.join(missing)}")

    sorted_pair = sorted([requester, target])
    existing_friend = db.query(UserFriend).filter(
        UserFriend.user_id == sorted_pair[0],
        UserFriend.friend_user_id == sorted_pair[1]
    ).first()
    if existing_friend:
        return {
            "status": "success",
            "data": {
                "invitation": None,
                "already_friends": True,
                "auto_accepted": False
            },
            "message": "已經是好友，無需再次邀請"
        }

    reverse_pending = db.query(FriendInvitation).filter(
        FriendInvitation.requester_user_id == target,
        FriendInvitation.target_user_id == requester,
        FriendInvitation.status == InvitationStatus.PENDING.value
    ).first()
    if reverse_pending:
        reverse_pending.status = InvitationStatus.ACCEPTED.value
        reverse_pending.responded_at = datetime.utcnow()
        try:
            db.add(reverse_pending)
            _create_friendship(db, requester, target)
            db.commit()
            db.refresh(reverse_pending)
        except Exception as exc:
            db.rollback()
            raise HTTPException(status_code=500, detail=f"接受好友邀請失敗: {str(exc)}")
        return {
            "status": "success",
            "data": {
                "invitation": reverse_pending.to_dict(),
                "already_friends": False,
                "auto_accepted": True
            },
            "message": "對方已有邀請，已自動成為好友"
        }

    existing_invite = db.query(FriendInvitation).filter(
        FriendInvitation.requester_user_id == requester,
        FriendInvitation.target_user_id == target,
        FriendInvitation.status == InvitationStatus.PENDING.value
    ).first()
    if existing_invite:
        return {
            "status": "success",
            "data": {
                "invitation": existing_invite.to_dict(),
                "already_friends": False,
                "auto_accepted": False
            },
            "message": "已送出邀請，等待對方回應"
        }

    invite = FriendInvitation(
        requester_user_id=requester,
        target_user_id=target,
        status=InvitationStatus.PENDING.value,
        message=_sanitize_message(payload.message)
    )
    try:
        db.add(invite)
        db.commit()
        db.refresh(invite)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"建立好友邀請失敗: {str(exc)}")

    # TODO: 通知鈴模組通知對方

    return {
        "status": "success",
        "data": {
            "invitation": invite.to_dict(),
            "already_friends": False,
            "auto_accepted": False
        },
        "message": "已送出好友邀請"
    }


@router.get(
    "/friends/pending",
    response_model=PendingInvitesResponse,
    summary="取得好友邀請列表",
    response_description="取得待處理邀請"
)
def list_pending_invites(request: Request, db: Session = Depends(get_db)):
    current_user_id = resolve_request_userid(request, db, None)
    incoming = db.query(FriendInvitation).filter(
        FriendInvitation.target_user_id == current_user_id,
        FriendInvitation.status == InvitationStatus.PENDING.value
    ).order_by(FriendInvitation.created_at.desc()).all()
    outgoing = db.query(FriendInvitation).filter(
        FriendInvitation.requester_user_id == current_user_id,
        FriendInvitation.status == InvitationStatus.PENDING.value
    ).order_by(FriendInvitation.created_at.desc()).all()

    return {
        "status": "success",
        "data": {
            "incoming": [inv.to_dict() for inv in incoming],
            "outgoing": [inv.to_dict() for inv in outgoing]
        },
        "message": "取得待處理好友邀請"
    }


@router.post(
    "/friends/{invite_id}/respond",
    response_model=RespondInviteResponse,
    summary="回應好友邀請",
    response_description="接受或拒絕好友邀請"
)
def respond_invite(invite_id: int, payload: RespondInviteRequest, request: Request, db: Session = Depends(get_db)):
    current_user_id = resolve_request_userid(request, db, None)
    invite = db.query(FriendInvitation).filter(FriendInvitation.id == invite_id).first()
    if not invite:
        raise HTTPException(status_code=404, detail="找不到邀請")
    if invite.status != InvitationStatus.PENDING.value:
        raise HTTPException(status_code=400, detail="邀請已處理")
    if invite.target_user_id != current_user_id:
        raise HTTPException(status_code=403, detail="無權限回應此邀請")

    invite.status = InvitationStatus.ACCEPTED.value if payload.accept else InvitationStatus.DECLINED.value
    invite.responded_at = datetime.utcnow()
    try:
        db.add(invite)
        if payload.accept:
            _create_friendship(db, invite.requester_user_id, invite.target_user_id)
        db.commit()
        db.refresh(invite)
    except Exception as exc:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"更新邀請狀態失敗: {str(exc)}")

    return {
        "status": "success",
        "data": invite.to_dict(),
        "message": "已接受邀請" if payload.accept else "已拒絕邀請"
    }
